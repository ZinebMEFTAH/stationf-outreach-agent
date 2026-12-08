#!/usr/bin/env python3
"""
Email address reachability check.

Checks whether an email address is likely deliverable using:
  1. MX record lookup  — is the domain wired to receive mail at all?
  2. SMTP RCPT TO probe — does the specific address exist? (best-effort;
     catch-all servers return 250 regardless, but 5xx rejections are definitive)

Usage (CLI):
  python email_verify.py email@domain.com
  → prints result, exits 0 if probably reachable, 1 if definitely not

Usage (module):
  from email_verify import verify, build_patterns

  ok, confidence, reason = verify("alice@acme.io")
  # confidence: "smtp_ok" | "mx_only" | "unverifiable"

  for email in build_patterns("alice", "dupont", "acme.io"):
      ok, conf, reason = verify(email, smtp=True)
      if ok:
          print(f"Use {email} ({conf})")
          break
"""
from __future__ import annotations

import json
import os
import re
import smtplib
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from unicodedata import normalize, category

# ── LA CLÉ HUNTER DOIT ÊTRE LÀ QUEL QUE SOIT L'APPELANT (2026-10-08) ────────────────────────
# `verify_via_api` lit `os.environ["HUNTER_API_KEY"]` et rend None quand elle manque — en
# SILENCE, puis on retombe sur la sonde SMTP. Or seule `config` chargeait `.env`, et seulement à
# son import : tout point d'entrée qui n'importait pas `config` d'abord vérifiait donc à
# l'aveugle. Mesuré sur ce Mac : Hunter annonçait « ok, 24 vérifications restantes » pendant que
# `verify_via_api` rendait None et que la sonde SMTP se faisait rejeter (550, IP résidentielle).
# Résultat, toute adresse revenait « unverifiable » et aucune n'était jugée envoyable.
# On charge ici, sans passer par `config`, pour n'ajouter aucun couplage : ce module est celui
# qui a besoin de la clé, c'est à lui de s'assurer qu'elle est là.
try:
    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv(Path(__file__).parent / ".env")
except Exception:
    pass                      # sans dotenv on garde l'ancien comportement : dégradation, pas erreur


# ---------------------------------------------------------------------------
# Verification cache (persistent) — conserves the paid Hunter quota
# ---------------------------------------------------------------------------
# The Hunter free tier is only ~100 verifications/month, and the same address is
# checked repeatedly (every send, every follow-up, re-runs). We cache each API
# verdict so a given mailbox costs at most ONE Hunter call per TTL window.
_CACHE_PATH = Path(__file__).parent / "cache" / "verify_cache.json"
_CACHE_TTL_DAYS = 30


def _cache_load() -> dict:
    try:
        return json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _cache_get(email: str) -> tuple[bool, str, str] | None:
    rec = _cache_load().get(email.strip().lower())
    if not rec:
        return None
    if time.time() - rec.get("ts", 0) > _CACHE_TTL_DAYS * 86400:
        return None
    return rec["reachable"], rec["confidence"], rec["reason"]


def _cache_put(email: str, result: tuple[bool, str, str]) -> None:
    reachable, conf, reason = result
    try:
        data = _cache_load()
        data[email.strip().lower()] = {
            "reachable": reachable, "confidence": conf, "reason": reason, "ts": time.time(),
        }
        _CACHE_PATH.parent.mkdir(exist_ok=True)
        tmp = _CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_CACHE_PATH)
    except Exception:
        pass  # cache is best-effort; never let it break verification


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def strip_diacritics(s: str) -> str:
    return "".join(c for c in normalize("NFD", s) if category(c) != "Mn")


def build_patterns(first: str, last: str, domain: str) -> list[str]:
    """Return common email patterns for a person at a domain, ordered by real-world frequency
    at French companies. The first that verifies wins (and on a catch-all domain the first is
    returned as the best guess), so the most-likely pattern leads. Diacritics stripped,
    lowercased; malformed/duplicate patterns dropped.
    """
    f = strip_diacritics(first).lower().strip()
    l = strip_diacritics(last).lower().strip()
    d = domain.lower().strip()
    fi = f[0] if f else ""
    candidates = [
        f"{f}.{l}@{d}",     # prenom.nom  — dominant FR corporate pattern
        f"{f}@{d}",         # prenom      — small teams / founders
        f"{fi}.{l}@{d}",    # p.nom
        f"{f}-{l}@{d}",     # prenom-nom
        f"{f}{l}@{d}",      # prenomnom
        f"{fi}{l}@{d}",     # pnom
        f"{l}@{d}",         # nom
    ]
    seen: set[str] = set()
    out: list[str] = []
    for p in candidates:
        local = p.split("@", 1)[0]
        if not local or local[0] in ".-" or local[-1] in ".-" or ".." in local or p in seen:
            continue
        seen.add(p)
        out.append(p)
    return out


def _mx_via_dig(domain: str) -> str | None:
    """Return the highest-priority MX hostname, or None."""
    try:
        out = subprocess.check_output(
            ["dig", "+short", "MX", domain],
            timeout=5,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        records = []
        for line in out.strip().splitlines():
            parts = line.split()
            if len(parts) == 2:
                try:
                    records.append((int(parts[0]), parts[1].rstrip(".")))
                except ValueError:
                    pass
        if records:
            return sorted(records)[0][1]
    except Exception:
        pass
    return None


def _mx_fallback(domain: str) -> str | None:
    """Fallback: resolve A record for mail.DOMAIN (common for small providers)."""
    for prefix in ("mail", "smtp"):
        try:
            socket.getaddrinfo(f"{prefix}.{domain}", 25)
            return f"{prefix}.{domain}"
        except OSError:
            pass
    return None


def check_mx(domain: str) -> tuple[bool, str | None]:
    """Return (has_mx, mx_hostname_or_None)."""
    mx = _mx_via_dig(domain)
    if mx:
        return True, mx
    fb = _mx_fallback(domain)
    if fb:
        return True, fb
    # Last resort: check if domain resolves at all
    try:
        socket.getaddrinfo(domain, None)
        return True, None  # domain live but MX unknown
    except OSError:
        return False, None


# ⚠ UN REFUS DE POLITIQUE N'EST PAS UNE BOÎTE MORTE (2026-11-03). « 550 5.7.1 Service
#   unavailable, Client host [IP] blocked using Spamhaus » refuse NOTRE connexion (une IP
#   résidentielle), pas l'adresse. Lu comme « invalid », il faisait refuser l'envoi de toute
#   adresse chez un hébergeur qui filtre ces IP — Saegus le premier. Seul un refus qui parle de
#   la BOÎTE (5.1.x, « user unknown », « does not exist ») la déclare inexistante.
_POLITIQUE = re.compile(r"\b5\.7\.\d|client host|blocked|spamhaus|blacklist|policy|"
                        r"not permitted|access denied|service unavailable|reputation", re.I)


# Ce qui dit, sans ambiguïté, que la BOÎTE n'existe pas. Passe AVANT la politique : chez
# Microsoft 365, « 550 5.4.1 Recipient address rejected: Access denied » est le refus d'un
# destinataire inconnu (Directory-Based Edge Blocking), malgré son « Access denied ».
_BOITE_MORTE = re.compile(r"\b5\.1\.\d|5\.4\.1 recipient address rejected|user unknown|"
                          r"does not exist|no such user|recipient not found|unknown recipient|"
                          r"invalid recipient|mailbox not found", re.I)


def rcpt_verdict(code: int, text: str) -> str:
    """'accepted' (250) | 'invalid' (la boîte n'existe pas) | 'inconclusive' (tout le reste)."""
    if code == 250:
        return "accepted"
    if code >= 500 and _BOITE_MORTE.search(text or ""):
        return "invalid"
    if code >= 500 and not _POLITIQUE.search(text or ""):
        return "invalid"
    return "inconclusive"


# ⚠ LE PORT 25 DÉPEND DU RÉSEAU, ET UN PORT FERMÉ COÛTAIT 12 À 48 SECONDES PAR ADRESSE
#   (2026-11-04). Fermé sur la VM, et sur le Mac dès qu'elle passe en partage de connexion
#   mobile : chaque sonde attendait le délai de chaque IP de chaque serveur MX, pour rendre
#   `mx_only` à la fin. Le bouton email en essayait trois d'affilée — deux minutes pour rien.
#   Un seul essai rapide, gardé dix minutes, décide pour toutes les sondes qui suivent.
_PORT25: dict = {"ouvert": None, "v4": None, "v6": None, "ts": 0.0}


def _port25_familles(ttl: float = 600.0) -> tuple[bool, bool]:
    """(IPv4 ouvert, IPv6 ouvert) vers le port 25, mesuré une fois pour dix minutes.

    ⚠ LES DEUX NE VONT PAS ENSEMBLE (2026-11-11). Sa ligne fixe Orange ferme le port 25 en IPv4
      et le laisse OUVERT en IPv6 : le test, qui ne regardait que l'IPv4, déclarait toute sonde
      impossible chez elle — alors que les serveurs joignables en IPv6 (Google Workspace, donc
      la plupart des startups) y répondent très bien.
    """
    with _LOCK_PORT25:
        if _PORT25["v4"] is not None and time.time() - _PORT25["ts"] < ttl:
            return _PORT25["v4"], _PORT25["v6"]
    etat = {}
    for cle, famille in (("v4", socket.AF_INET), ("v6", socket.AF_INET6)):
        try:
            ip = socket.getaddrinfo("aspmx.l.google.com", 25, famille, socket.SOCK_STREAM)[0][4]
            with socket.create_connection(ip[:2], timeout=3):
                etat[cle] = True
        except OSError:
            etat[cle] = False
    with _LOCK_PORT25:
        _PORT25.update(v4=etat["v4"], v6=etat["v6"], ouvert=etat["v4"] or etat["v6"],
                       ts=time.time())
    return etat["v4"], etat["v6"]


def _port25_ouvert(ttl: float = 600.0) -> bool:
    """Une sonde est-elle possible d'ici, vers AU MOINS une partie des serveurs ?"""
    v4, v6 = _port25_familles(ttl)
    return bool(v4 or v6)


def _port25_pour(host: str) -> bool:
    """Peut-on joindre CE serveur sur le port 25 ? Répond tout de suite : sans cela, une sonde
    vers un serveur IPv4 seul attendait son délai entier sur une ligne où l'IPv4 est fermé."""
    v4, v6 = _port25_familles()
    if v4:
        return True
    if not v6 or not host:
        return False
    try:
        # ⚠ macOS rend une adresse IPv4 DÉGUISÉE (« ::ffff:194.165… ») pour un serveur sans IPv6 :
        #   elle passe par l'IPv4, donc par le port fermé. Seule une vraie adresse IPv6 compte.
        return any(not a[4][0].lower().startswith("::ffff:")
                   for a in socket.getaddrinfo(host, 25, socket.AF_INET6, socket.SOCK_STREAM))
    except OSError:
        return False


_LOCK_PORT25 = threading.Lock()


def verification_possible() -> tuple[bool, str]:
    """(possible, pourquoi) : peut-on prouver qu'une boîte existe, ici et maintenant ?

    Hunter (quota du mois) ou la sonde SMTP (port 25 ouvert). Sans l'un ni l'autre, une adresse
    devinée ne peut que rendre `mx_only` : inutile de la proposer, et inutile d'attendre."""
    key = os.environ.get("HUNTER_API_KEY", "").strip()
    if key and _hunter_budget_ok(key):
        return True, "Hunter"
    if _port25_ouvert():
        return True, "sonde SMTP"
    quota = ""
    if key:
        cache = _hunter_acct_full()
        reste, reprise = cache.get("remaining"), cache.get("reset_date")
        quota = (f"quota Hunter atteint ({reste} vérifications restantes, réserve comprise"
                 + (f", il repart le {reprise}" if reprise else "") + ")") if reste is not None \
            else "quota Hunter atteint"
    else:
        quota = "pas de clé Hunter"
    return False, f"{quota}, et le port 25 est fermé sur ce réseau"


def _hunter_acct_full() -> dict:
    try:
        return json.loads(_HUNTER_ACCT_CACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


# CE QUE L'ON SAIT DÉJÀ DE CE SERVEUR (2026-11-11). `offer_people.sonde_du_domaine` explore chaque
# domaine une fois et note dans cache/email_formats.json : avec QUEL expéditeur il répond, et quelle
# adresse TÉMOIN (une boîte qui existe) prouve qu'il dit vrai. Lu ici sans importer offer_people.
_PROFILS_SONDE = Path(__file__).parent / "cache" / "email_formats.json"


def _profil_sonde(domain: str) -> dict:
    try:
        e = json.loads(_PROFILS_SONDE.read_text(encoding="utf-8")).get(domain) or {}
    except Exception:
        return {}
    return e if e.get("sonde") else {}


def expediteur_de_sonde() -> str:
    """L'adresse nommée comme expéditeur quand un serveur refuse l'expéditeur vide : la boîte
    d'envoi du projet, celle dont ses emails partent de toute façon. Aucun message n'est émis."""
    return (os.environ.get("EMAIL_ADDRESS") or "").strip()


def _smtp_probe(email: str, mx_host: str, timeout: int = 6, sender: str | None = None,
                temoins: list[str] | None = None) -> tuple[str, str]:
    """RCPT TO probe on port 25, WITH catch-all detection.

    Returns (status, reason), status ∈ {"ok", "invalid", "catchall", "inconclusive"}:
      ok          — mailbox accepted AND a random control address was rejected (confirmed)
      catchall    — mailbox accepted but a random control address was ALSO accepted, so the
                    domain accepts everything → the specific mailbox is NOT confirmed
      invalid     — hard 5xx rejection, FROM A SERVER PROVEN TO TELL THE TRUTH (see below)
      inconclusive— port 25 blocked / timeout / soft error / a refusal that proves nothing

    ⚠ UN REFUS NE VAUT « INVALIDE » QUE SI LE SERVEUR ACCEPTE UNE BOÎTE QUI EXISTE (2026-11-11).
      Mesuré : EDF refuse TOUT quand l'expéditeur est vide (« Rejected by bounce verification »),
      postmaster@ compris — et répond juste dès qu'on nomme un expéditeur (une adresse publiée
      acceptée, une adresse au hasard refusée). AXA répond juste mais n'a PAS de postmaster@.
      Sans témoin accepté, chaque adresse y revenait « morte », réelle comprise.
      `sender` et `temoins` viennent du profil du domaine quand il existe ; sinon expéditeur vide
      et postmaster@ pour témoin, comme avant.
    """
    import random
    import string
    if not _port25_pour(mx_host):
        return "inconclusive", "port 25 fermé sur ce réseau vers ce serveur : sonde SMTP impossible"
    domain = email.split("@")[-1]
    if sender is None:
        profil = _profil_sonde(domain)
        sender = expediteur_de_sonde() if profil.get("sonde_sender") == "real" else ""
        if temoins is None and profil.get("sonde_control"):
            temoins = [profil["sonde_control"]]
    temoins = [t for t in (temoins or ["postmaster@" + domain]) if t and t.lower() != email.lower()]
    control = "".join(random.choices(string.ascii_lowercase, k=16)) + "@" + domain
    try:
        with smtplib.SMTP(mx_host, 25, timeout=timeout) as s:
            s.ehlo("verify.check")
            mcode, _ = s.mail(sender or "")
            if mcode >= 400:
                return "inconclusive", f"SMTP {mcode} : expéditeur de sonde refusé"
            code, msg = s.rcpt(email)
            verdict = rcpt_verdict(code, msg.decode(errors="replace"))
            if verdict == "invalid":
                for t in temoins[:3]:
                    try:
                        tcode, _ = s.rcpt(t)
                    except smtplib.SMTPException:
                        tcode = 0
                    if tcode == 250:
                        return "invalid", f"SMTP {code}: {msg.decode(errors='replace')[:80]}"
                return "inconclusive", (f"SMTP {code}, et aucune boîte témoin acceptée : rien ne "
                                        f"prouve que ce serveur dise vrai")
            if verdict != "accepted":
                return verdict, f"SMTP {code}: {msg.decode(errors='replace')[:80]}"
            if code != 250:
                return "inconclusive", f"SMTP {code} (inconclusive)"
            # Target accepted — probe a random address to detect a catch-all domain.
            ccode, _ = s.rcpt(control)
            if ccode == 250:
                return "catchall", "SMTP 250 but domain is catch-all (mailbox unconfirmed)"
            return "ok", "SMTP 250 (mailbox confirmed)"
    except smtplib.SMTPConnectError:
        return "inconclusive", "SMTP port 25 blocked"
    except smtplib.SMTPException as e:
        return "inconclusive", f"SMTP error: {e}"
    except (OSError, UnicodeEncodeError) as e:
        return "inconclusive", f"network/encoding: {e}"


# ---------------------------------------------------------------------------
# API verification (Hunter.io) — works even when outbound port 25 is blocked
# (e.g. on the cloud VM where port 25 is blocked), which is exactly when the SMTP probe can't.
# ---------------------------------------------------------------------------

_HUNTER_ACCT_CACHE = Path(__file__).parent / "cache" / "hunter_account.json"
_HUNTER_ACCT_TTL = 1800  # re-check the real balance at most every 30 min (the endpoint is free)


def _hunter_acct_cached() -> tuple[int, float] | None:
    """Last-known (remaining, ts) from the account cache — at ANY age. None if absent."""
    rec = _hunter_acct_record()
    if rec is None:
        return None
    return rec[0], rec[1]


def _hunter_acct_record() -> tuple[int, float, str | None] | None:
    """Last-known (remaining, ts, reset_date) from the account cache — at ANY age.

    `reset_date` is Hunter's own "YYYY-MM-DD" for when the quota refills, or None for a
    record written before this field was stored. It is NOT the 1st of the month: the cycle
    follows the day the account was created (this one resets on the 13th). Pacing the spend
    against a calendar month therefore empties the tank ~12 days before it actually refills,
    which is the exact front-load-then-go-dark shape verification_paced_cap() exists to stop.
    """
    try:
        rec = json.loads(_HUNTER_ACCT_CACHE.read_text(encoding="utf-8"))
        reset = rec.get("reset_date")
        return int(rec["remaining"]), float(rec["ts"]), (str(reset) if reset else None)
    except Exception:
        return None


# Why the last live /v2/account probe failed, as (state, detail) — or None when it worked.
# Lets hunter_health() tell "the key is dead" apart from "the network blipped": the first
# needs a human, the second fixes itself.
_LAST_ACCT_ERROR: tuple[str, str] | None = None


def hunter_health() -> tuple[str, str]:
    """Is mailbox verification actually working? Returns (state, human-readable detail).

    States: ``ok`` | ``low`` | ``exhausted`` | ``dead_key`` | ``unreachable`` | ``no_key``.

    Everything except ``ok``/``low`` means the send gate degrades every address to
    ``mx_only`` and therefore refuses nearly every cold send. On a port-25-blocked host
    (the GCP VM) Hunter is the ONLY verification path, so this is a single point of
    failure for the whole outreach pipeline — and until this function existed it failed
    silently. On 2026-09-02 that cost a full day: 7 cold sends planned, 1 delivered.
    """
    import os
    import config
    key = (os.environ.get("HUNTER_API_KEY", "") or getattr(config, "HUNTER_API_KEY", "") or "").strip()
    if not key:
        return "no_key", "HUNTER_API_KEY is not set"
    remaining = hunter_remaining(key)
    if remaining is None:
        state, detail = _LAST_ACCT_ERROR or ("unreachable", "no response and no cached balance")
        if state == "dead_key":
            return "dead_key", f"Hunter rejected the API key ({detail})"
        return "unreachable", f"Hunter /v2/account did not answer ({detail})"
    margin = config.HUNTER_SAFETY_MARGIN
    if remaining <= margin:
        return "exhausted", f"{remaining} verifications left (self-throttles at {margin})"
    if remaining <= margin + 15:
        return "low", f"{remaining} verifications left (self-throttles at {margin})"
    return "ok", f"{remaining} verifications left"


def hunter_remaining(key: str) -> int | None:
    """Real remaining Hunter verifications from the free /v2/account endpoint (cached ~30min).

    Authoritative — reflects spend from ANY source — so the budget guard can never exceed the
    true 100/month even if verifications were used elsewhere. Returns None if unavailable
    (no fresh cache and the live fetch failed). Callers that can tolerate a stale value should
    use _hunter_acct_cached() as a backstop.
    """
    cached = _hunter_acct_cached()
    if cached is not None and time.time() - cached[1] < _HUNTER_ACCT_TTL:
        return cached[0]
    import urllib.error
    import urllib.request
    global _LAST_ACCT_ERROR
    try:
        with urllib.request.urlopen(
                f"https://api.hunter.io/v2/account?api_key={key}", timeout=10) as resp:
            _acct = json.load(resp)["data"]
            v = _acct["requests"]["verifications"]
        remaining = int(v["available"]) - int(v["used"])
        # Hunter publishes when the quota refills; it was being fetched and thrown away.
        reset_date = str(_acct.get("reset_date") or "") or None
        _LAST_ACCT_ERROR = None
    except urllib.error.HTTPError as e:
        # 401/403 = the key itself is rejected (revoked, regenerated, typo'd). That is an
        # ACTIONABLE outage, not a blip: verification goes blind until a human fixes .env.
        _LAST_ACCT_ERROR = ("dead_key" if e.code in (401, 403) else "http_error",
                            f"HTTP {e.code} from /v2/account")
        return None
    except Exception as e:
        _LAST_ACCT_ERROR = ("unreachable", f"{type(e).__name__}: {e}")
        return None
    try:
        _HUNTER_ACCT_CACHE.parent.mkdir(exist_ok=True)
        _HUNTER_ACCT_CACHE.write_text(
            json.dumps({"remaining": remaining, "ts": time.time(),
                        "reset_date": reset_date}), encoding="utf-8")
    except Exception:
        pass
    return remaining


def _hunter_budget_ok(key: str) -> bool:
    """Fail-CLOSED quota guard: may we spend one more Hunter verification?

    Priority of evidence, most→least authoritative:
      1. Hunter's real remaining balance (fresh cache or live fetch).
      2. If the live fetch is unavailable: the last-known real balance MINUS our own spend
         recorded since that reading (conservative — never assumes external spend stopped).
      3. If we've never seen a real balance: a local monthly-count cap.
    When exhausted, callers degrade to the SMTP/MX path.
    """
    import config
    import usage_budget
    remaining = hunter_remaining(key)
    if remaining is not None:
        return remaining > config.HUNTER_SAFETY_MARGIN
    stale = _hunter_acct_cached()
    if stale is not None:
        spent_since = usage_budget.count("hunter_verify", window_seconds=max(0.0, time.time() - stale[1]))
        return (stale[0] - spent_since) > config.HUNTER_SAFETY_MARGIN
    ok, _ = usage_budget.allow("hunter_verify", per_month=config.HUNTER_MONTHLY_BUDGET)
    return ok


# Hunter is the ONLY verifier that works on the VM (port 25 is blocked, so the SMTP probe can
# never return better than mx_only — which the send gate refuses). That makes a single dropped
# HTTPS connection expensive: on 2026-09-03 one unreachable run degraded every address to
# mx_only and the day logged 40+ "cold skipped — Hunter verify unreachable this run" lines
# instead of sending. So transient failures are retried; terminal ones are not.
_HUNTER_RETRY_WAITS = (1.5, 4.0)


def _hunter_get(url: str, timeout: int = 12) -> dict | None:
    """GET a Hunter endpoint, retrying only TRANSIENT failures.

    Retried: timeouts, dropped connections, 5xx, and 429 (Hunter's per-second rate limit).
    NOT retried: any other 4xx — a bad key or an exhausted plan cannot be fixed by asking again,
    and the caller must degrade immediately rather than stall the run for six seconds first.
    Returns the decoded JSON body, or None when every attempt failed.
    """
    import urllib.error
    import urllib.request
    for wait in (0.0,) + _HUNTER_RETRY_WAITS:
        if wait:
            time.sleep(wait)
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code != 429:
                return None
        except Exception:
            pass
    return None


# ── QUI TRAVAILLE LÀ, PLUTÔT QUE DEVINER (2026-10-08) ───────────────────────────────────────
# Pour son bouton de candidature il faut une PERSONNE, ou au moins une boîte qui existe. Deviner
# les locaux génériques coûte une vérification par essai et échoue le plus souvent : mesuré sur
# ChapsVision, `recrutement@`, `recrutements@` et `rh@` sont tous les trois déclarés
# undeliverable par Hunter — trois vérifications dépensées pour rien. Hunter sait pourtant LISTER
# les adresses qu'il connaît d'un domaine, avec le prénom, le nom et la FONCTION, en une requête.
# C'est la différence entre « j'écris à contact@ en espérant » et « j'écris à la personne qui
# recrute ».
# ⚠ CELA CONSOMME UNE RECHERCHE, pas une vérification : les deux quotas sont distincts chez
#   Hunter. Une requête par clic, jamais en boucle.
# ⚠ ON NE REND QUE CE QU'IL AFFIRME. Pas d'adresse reconstruite à partir d'un nom ici : c'est le
#   métier de contact_finder, et une adresse devinée n'a pas la même valeur de preuve.
_PEOPLE_CACHE = Path(__file__).parent / "cache" / "hunter_people.json"
_PEOPLE_TTL = 60 * 24 * 3600      # l'annuaire d'une entreprise ne change pas d'un mois sur l'autre


def _people_cached(domain: str) -> list[dict] | None:
    try:
        tout = json.loads(_PEOPLE_CACHE.read_text(encoding="utf-8"))
    except Exception:
        return None
    e = tout.get(domain)
    if isinstance(e, dict) and time.time() - e.get("ts", 0) < _PEOPLE_TTL:
        return e.get("people") or []
    return None


def _people_store(domain: str, people: list[dict], pattern: str = "") -> None:
    _cache_put_raw(domain, {"ts": time.time(), "people": people, "pattern": pattern})


_COUNT_TTL = 30 * 86400


def hunter_count(domain: str) -> dict | None:
    """Combien de personnes Hunter connaît sur ce domaine, et dans quels services — GRATUIT.

    ⚠ L'ENDPOINT `email-count` NE CONSOMME AUCUNE RECHERCHE (vérifié le 2026-10-16 : compteur à
      0/50 avant et après). Il dit AVANT de dépenser une recherche si Hunter connaît quelqu'un,
      et dans quel service : verisure.fr = 154 personnes, dont 34 en informatique, 30 en vente
      et 1 aux RH. Une recherche non filtrée de 10 personnes y tombait surtout sur la vente.
    Rend {"total": n, "department": {...}} ou None (panne : on ne sait pas, on ne conclut rien).
    """
    import os
    import urllib.parse
    key = os.environ.get("HUNTER_API_KEY", "").strip()
    if not key or not domain:
        return None
    ck = "count:" + domain
    try:
        e = json.loads(_PEOPLE_CACHE.read_text(encoding="utf-8")).get(ck)
        if isinstance(e, dict) and time.time() - e.get("ts", 0) < _COUNT_TTL:
            return e.get("data")
    except Exception:
        pass
    body = _hunter_get("https://api.hunter.io/v2/email-count?"
                       + urllib.parse.urlencode({"domain": domain, "api_key": key}))
    data = (body or {}).get("data")
    if not isinstance(data, dict):
        return None
    out = {"total": int(data.get("total") or 0), "department": data.get("department") or {}}
    _cache_put_raw(ck, {"ts": time.time(), "data": out})
    return out


_PEOPLE_LOCK = threading.Lock()


def _cache_put_raw(cle: str, valeur: dict) -> None:
    # ⚠ UN NOM TEMPORAIRE PROPRE À CHAQUE ÉCRITURE, sous verrou (2026-10-29). Le nom était fixe
    #   (`hunter_people.tmp`) : deux recherches de destinataire en parallèle se le partageaient,
    #   et un fichier publié à moitié se relit comme VIDE — donc chaque annuaire déjà payé
    #   était redemandé à Hunter, sur un quota de 50 recherches par mois.
    try:
        with _PEOPLE_LOCK:
            _PEOPLE_CACHE.parent.mkdir(parents=True, exist_ok=True)
            try:
                tout = json.loads(_PEOPLE_CACHE.read_text(encoding="utf-8"))
            except FileNotFoundError:
                tout = {}
            except Exception:
                return              # illisible : ne pas l'écraser par une version presque vide
            tout[cle] = valeur
            tmp = _PEOPLE_CACHE.with_name(f"{_PEOPLE_CACHE.name}.{os.getpid()}."
                                          f"{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(tout, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, _PEOPLE_CACHE)
    except Exception:
        pass


def hunter_pattern(domain: str) -> str:
    """Le format d'adresse du domaine selon Hunter (« {first}.{last} »), s'il a été vu."""
    try:
        tout = json.loads(_PEOPLE_CACHE.read_text(encoding="utf-8"))
    except Exception:
        return ""
    for k, e in tout.items():
        if (k == domain or k.startswith(domain + "|")) and isinstance(e, dict) and e.get("pattern"):
            return e["pattern"]
    return ""


def hunter_people(domain: str, limit: int = 10, department: str = "") -> list[dict]:
    """Les adresses que Hunter connaît sur ce domaine : value, name, position, confidence.

    ⚠ MIS EN CACHE 60 JOURS, ET C'EST LA CONTRAINTE RÉELLE DU BOUTON (2026-10-08). Le plan
      gratuit donne 50 RECHERCHES par mois, comptées séparément des 100 vérifications — mesuré
      ce jour-là, 41 recherches déjà consommées contre 82 vérifications, donc **9 recherches
      restantes contre 18 vérifications**. C'est la recherche qui trouve le recruteur, donc
      c'est elle qui plafonne le nombre de candidatures, et je l'avais annoncé à l'envers.
      Ses offres reviennent chez les mêmes employeurs (Capgemini, Thales, Docaposte apparaissent
      des dizaines de fois dans offers/), et un annuaire d'entreprise ne bouge pas en un mois :
      une recherche par ENTREPRISE au lieu d'une par CLIC.
    ⚠ UNE RÉPONSE VIDE EST MISE EN CACHE AUSSI. Sans cela, un domaine dont Hunter ne connaît
      personne serait re-interrogé à chaque clic et viderait le quota sur l'employeur le moins
      utile. C'est le même raisonnement que le cache des refus dans company_brief.
    """
    import os
    import urllib.parse
    key = os.environ.get("HUNTER_API_KEY", "").strip()
    if not key or not domain:
        return []
    # ⚠ UNE RECHERCHE FILTRÉE EST UNE AUTRE QUESTION : elle a sa propre clé de cache.
    cle = domain + ("|" + department if department else "")
    connu = _people_cached(cle)
    if connu is not None:
        return connu
    q = {"domain": domain, "api_key": key, "limit": limit}
    if department:
        q["department"] = department
    url = "https://api.hunter.io/v2/domain-search?" + urllib.parse.urlencode(q)
    body = _hunter_get(url)
    if body is None:
        # Une panne ou un quota épuisé parle de NOUS, pas du domaine : ne jamais la mettre en
        # cache, sinon cinq minutes d'indisponibilité deviennent deux mois de silence.
        return []
    out = []
    for e in (body.get("data", {}) or {}).get("emails", []) or []:
        adresse = (e.get("value") or "").strip()
        if not adresse:
            continue
        nom = " ".join(x for x in (e.get("first_name"), e.get("last_name")) if x).strip()
        out.append({
            "address": adresse,
            "name": nom,
            "position": (e.get("position") or "").strip(),
            "department": (e.get("department") or "").strip(),
            "confidence": e.get("confidence"),
            "type": (e.get("type") or "").strip(),      # personal | generic
        })
    _people_store(cle, out, pattern=(body.get("data", {}) or {}).get("pattern") or "")
    return out


# ── LE NOM DE L'ENTREPRISE, QUAND LE DOMAINE DU SITE N'EST PAS CELUI DES ADRESSES (2026-10-29) ──
# Groupe Pasteur Mutualité : le site est groupepasteurmutualite.fr, Hunter n'y connaît PERSONNE,
# et les quatre adresses génériques devinées ont échoué une à une — alors que Hunter connaît 63
# personnes de cette entreprise, toutes en @gpm.fr. Il les retrouve depuis le NOM, gratuitement
# pour le compte (vérifié : compteur des recherches inchangé). Même cas pour BNP Paribas, dont le
# site officiel trouvé est bnpparibas.net (2 personnes) et les adresses @bnpparibas.com.
def _co_key(company: str) -> str:
    s = normalize("NFKD", company or "").encode("ascii", "ignore").decode().lower()
    return " ".join("".join(c if c.isalnum() else " " for c in s).split())


def hunter_count_company(company: str) -> dict | None:
    """Comme hunter_count, mais depuis le NOM de l'entreprise — gratuit aussi. None = on ne sait pas."""
    import urllib.parse
    key = os.environ.get("HUNTER_API_KEY", "").strip()
    if not key or not (company or "").strip():
        return None
    ck = "count-co:" + _co_key(company)
    try:
        e = json.loads(_PEOPLE_CACHE.read_text(encoding="utf-8")).get(ck)
        if isinstance(e, dict) and time.time() - e.get("ts", 0) < _COUNT_TTL:
            return e.get("data")
    except Exception:
        pass
    body = _hunter_get("https://api.hunter.io/v2/email-count?"
                       + urllib.parse.urlencode({"company": company, "api_key": key}))
    data = (body or {}).get("data")
    if not isinstance(data, dict):
        return None
    out = {"total": int(data.get("total") or 0), "department": data.get("department") or {}}
    _cache_put_raw(ck, {"ts": time.time(), "data": out})
    return out


def hunter_people_company(company: str, limit: int = 10,
                          department: str = "") -> tuple[str, str, list[dict]]:
    """(domaine, organisation, personnes) que Hunter associe à ce NOM — UNE recherche, en cache.

    Le domaine rendu n'est qu'une proposition : c'est à l'appelant de vérifier qu'il s'agit bien
    de CETTE entreprise (recruiter le confronte au nom et à l'annonce), parce que Hunter résout
    un nom comme tout le monde, et qu'un homonyme reste possible. Mêmes règles de cache que
    hunter_people : une réponse vide est retenue, une panne jamais.
    """
    import urllib.parse
    key = os.environ.get("HUNTER_API_KEY", "").strip()
    if not key or not (company or "").strip():
        return "", "", []
    cle = "co:" + _co_key(company) + ("|" + department if department else "")
    try:
        e = json.loads(_PEOPLE_CACHE.read_text(encoding="utf-8")).get(cle)
        if isinstance(e, dict) and time.time() - e.get("ts", 0) < _PEOPLE_TTL:
            return e.get("domain") or "", e.get("organization") or "", e.get("people") or []
    except Exception:
        pass
    q = {"company": company, "api_key": key, "limit": limit}
    if department:
        q["department"] = department
    body = _hunter_get("https://api.hunter.io/v2/domain-search?" + urllib.parse.urlencode(q))
    if body is None:
        return "", "", []
    data = body.get("data", {}) or {}
    people = []
    for e in data.get("emails", []) or []:
        adresse = (e.get("value") or "").strip()
        if not adresse:
            continue
        nom = " ".join(x for x in (e.get("first_name"), e.get("last_name")) if x).strip()
        people.append({"address": adresse, "name": nom,
                       "position": (e.get("position") or "").strip(),
                       "department": (e.get("department") or "").strip(),
                       "confidence": e.get("confidence"), "type": (e.get("type") or "").strip()})
    dom = (data.get("domain") or "").strip().lower()
    org = (data.get("organization") or "").strip()
    _cache_put_raw(cle, {"ts": time.time(), "domain": dom, "organization": org,
                         "people": people, "pattern": data.get("pattern") or ""})
    if dom and people:
        # Le même annuaire, rangé sous son domaine : le clic suivant le retrouve par là aussi.
        _cache_put_raw(dom + ("|" + department if department else ""),
                       {"ts": time.time(), "people": people, "pattern": data.get("pattern") or ""})
    return dom, org, people


def verify_via_api(email: str) -> tuple[bool, str, str] | None:
    """Verify via Hunter.io if HUNTER_API_KEY is set in the environment.

    Returns (reachable, confidence, reason), or None if no key is configured or
    the API call fails (caller should then fall back to the SMTP probe).

    Hunter result → our confidence:
      result=deliverable / status=valid        → reachable, "api_valid"
      result=undeliverable / status=invalid     → NOT reachable, "api_invalid"
      accept_all / webmail / unknown / risky     → reachable, "api_risky"
    """
    import os
    key = os.environ.get("HUNTER_API_KEY", "").strip()
    if not key:
        return None
    # Serve a fresh cached verdict without spending quota.
    cached = _cache_get(email)
    if cached is not None and cached[1].startswith("api"):
        return cached
    # Quota self-throttle (fail-closed): stop before hitting the monthly limit; the caller
    # then degrades to the SMTP/MX path exactly as when no key is set.
    if not _hunter_budget_ok(key):
        return None
    import urllib.parse
    url = ("https://api.hunter.io/v2/email-verifier?"
           + urllib.parse.urlencode({"email": email, "api_key": key}))
    body = _hunter_get(url)
    if body is None:
        return None  # API unreachable / quota / error → fall back to SMTP probe
    data = body.get("data", {})
    import usage_budget
    usage_budget.record("hunter_verify")  # count the spend for the local ledger / /status
    result = (data.get("result") or "").lower()
    status = (data.get("status") or "").lower()
    if result == "undeliverable" or status in ("invalid", "disposable"):
        verdict = (False, "api_invalid", f"Hunter: status={status} result={result}")
    elif result == "deliverable" or status == "valid":
        verdict = (True, "api_valid", f"Hunter: status={status} result={result}")
    else:
        verdict = (True, "api_risky", f"Hunter: status={status} result={result}")
    _cache_put(email, verdict)  # cache real verdicts only (not transient None/errors)
    return verdict


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def verify(email: str, smtp: bool = True, use_api: bool = True) -> tuple[bool, str, str]:
    """
    Returns (reachable, confidence, reason).

    reachable:  True  = safe to send to this address
                False = do NOT send; try another pattern / skip
    confidence: "api_valid"    — verification API says deliverable (strongest)
                "api_risky"     — API: catch-all/unknown (domain alive, mailbox unsure)
                "api_invalid"   — API says undeliverable (definitively bad)
                "smtp_ok"       — SMTP confirmed the specific mailbox (control addr rejected)
                "smtp_catchall" — domain accepts everything; mailbox NOT confirmed (a guess)
                "mx_only"       — MX ok, SMTP inconclusive (port 25 blocked / soft error)
                "unverifiable"  — no MX / hard 5xx rejection; do not send

    Order of preference: API (works behind blocked port 25) → SMTP probe → MX-only.

    ``use_api=False`` skips the paid Hunter call — used during enrichment/pattern-guessing,
    where we only need a cheap MX signal to propose a candidate. The authoritative Hunter
    check is then spent once, at SEND time, on the single address we actually email.
    """
    if "@" not in email:
        return False, "unverifiable", "not an email address"

    # 1. Authoritative API check first (if a key is configured and API use is allowed)
    if use_api:
        api = verify_via_api(email)
        if api is not None:
            return api

    # 2. Fall back to MX + SMTP probe
    domain = email.split("@")[-1].lower()
    has_mx, mx_host = check_mx(domain)

    if not has_mx:
        return False, "unverifiable", f"no MX records for {domain}"

    if not smtp or mx_host is None:
        return True, "mx_only", f"MX ok ({mx_host or 'unknown'}), SMTP not probed"

    status, reason = _smtp_probe(email, mx_host)
    if status == "ok":
        return True, "smtp_ok", reason
    elif status == "invalid":
        return False, "unverifiable", reason
    elif status == "catchall":
        return True, "smtp_catchall", reason
    else:
        return True, "mx_only", reason


def find_valid_pattern(
    first: str,
    last: str,
    domain: str,
    max_tries: int = 3,
    smtp: bool = True,
    use_api: bool = False,
) -> tuple[str | None, str, str]:
    """
    Try email patterns for (first, last) at domain.
    Returns (email_or_None, confidence, reason).

    Falls back to None if all patterns fail MX check.
    Stops at first pattern that passes (smtp_ok or mx_only).

    ``use_api`` defaults to False here: pattern-guessing is enrichment work, so it stays
    off the paid Hunter quota — the guess is confirmed authoritatively at send time.
    """
    for email in build_patterns(first, last, domain)[:max_tries]:
        ok, conf, reason = verify(email, smtp=smtp, use_api=use_api)
        if ok:
            return email, conf, reason
        if conf == "unverifiable" and "no MX" in reason:
            # Domain is dead — no point trying more patterns
            return None, conf, reason

    # All patterns exhausted — fall back to generic contact address
    generic = f"contact@{domain}"
    ok, conf, reason = verify(generic, smtp=smtp, use_api=use_api)
    if ok:
        return generic, f"{conf}+fallback", reason
    return None, "unverifiable", f"all patterns + contact@ failed for {domain}"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        sys.exit(0)

    # Load .env into os.environ — verify_via_api() reads HUNTER_API_KEY from the process
    # environment, and nothing else in this module's CLI path imports config, so the manual
    # check silently skipped Hunter and reported mx_only even on a perfectly healthy key.
    # That is the one command a human runs to ASK whether verification works (CLAUDE.md), so
    # it answering "degraded" when it is fine is worse than no check at all.
    import config  # noqa: F401  (import side-effect: dotenv -> os.environ)

    addr = sys.argv[1]
    use_smtp = "--no-smtp" not in sys.argv
    ok, conf, reason = verify(addr, smtp=use_smtp)
    icon = "✅" if ok else "❌"
    print(f"{icon} {addr}  [{conf}]  {reason}")
    sys.exit(0 if ok else 1)
