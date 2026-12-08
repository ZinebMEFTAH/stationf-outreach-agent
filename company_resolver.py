"""Resolve a company *name* → its real email *domain*.

The discovery-only sources (Welcome to the Jungle, HelloWork) give us a company name
but hide the employer's website, so rows land with a guessed `contact@<slug>.com` that
is usually wrong. This module turns the name into the real domain using Clearbit's
**free, key-less** company autocomplete API, then sanity-checks it has MX records so we
never hand a dead domain to the email-derivation step.

Used by contact_finder (which auto-resolves when it has no domain) and callable directly:

    python company_resolver.py "Ippon Technologies"      # -> ippon.tech

Results are cached in cache/company_domains.json so repeat runs don't re-hit the API.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

CLEARBIT_URL = "https://autocomplete.clearbit.com/v1/companies/suggest?query="
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")

_CACHE_PATH = Path(__file__).resolve().parent / "cache" / "company_domains.json"

# TLD preference — France-relevant + common tech TLDs rank above foreign country TLDs,
# which helps avoid same-name companies in other countries (e.g. *.it / *.ru false hits).
_TLD_SCORE = {"fr": 16, "com": 13, "io": 9, "ai": 9, "co": 7, "tech": 7, "eu": 6, "net": 4}

# TLDs a French/EU employer plausibly uses (generic + fr/eu). Anything in _FOREIGN_TLDS
# is treated as a different-country same-name company and rejected — we'd rather resolve
# nothing than email the wrong company (the anti-bounce gate checks deliverability, not
# identity, so a wrong-but-live domain would slip through).
_GOOD_TLDS = {"com", "fr", "io", "ai", "co", "eu", "tech", "net", "org", "app", "dev", "xyz"}
_FOREIGN_TLDS = {"ru", "it", "kz", "ae", "qa", "kw", "cn", "in", "br", "de", "es", "pl",
                 "uk", "us", "ca", "jp", "kr", "tr", "nl", "be", "ch", "mx", "ar", "za",
                 "ng", "sa", "id", "vn", "th", "pt", "se", "no", "dk", "fi", "gr", "ro",
                 "lu", "at", "ie", "cz", "hu", "au", "nz", "sg", "hk", "tw", "ph", "my",
                 "il", "eg", "cl", "co.uk", "ua", "by", "lt", "lv", "ee", "sk", "si", "hr"}


def _norm(s: str) -> str:
    """Lowercase, drop accents/punctuation, collapse spaces, strip company suffixes."""
    s = (s or "").lower()
    s = (s.replace("é", "e").replace("è", "e").replace("ê", "e").replace("à", "a")
           .replace("â", "a").replace("ç", "c").replace("ù", "u").replace("ô", "o")
           .replace("î", "i").replace("ï", "i").replace("û", "u"))
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\b(sas|sa|sarl|inc|ltd|llc|gmbh|group|groupe|technologies|technology|"
               r"solutions|consulting|labs|studio|france|paris)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _norm(s).replace(" ", ""))


_MISS_PATH = _CACHE_PATH.with_name("company_domains_miss.json")
_MISS_TTL_DAYS = 14
_LOCK = threading.Lock()


def _load_cache() -> dict:
    try:
        return json.loads(_CACHE_PATH.read_text())
    except Exception:
        return {}


def _save_cache(cache: dict) -> None:
    """⚠ ÉCRITURE ATOMIQUE (2026-10-16) : huit recherches en parallèle écrivaient le même fichier
    et l'ont laissé illisible (« Extra data ») — et un cache illisible se lit comme VIDE, donc
    chaque recherche repartait de zéro sans que rien ne le dise. Fichier temporaire + rename,
    sous verrou, et on fusionne avec ce qu'un autre a écrit entre-temps."""
    try:
        with _LOCK:
            _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            disque = _load_cache()
            disque.update(cache)
            tmp = _CACHE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(disque, indent=2, ensure_ascii=False))
            os.replace(tmp, _CACHE_PATH)
    except Exception:
        pass


def _miss_recent(key: str) -> bool:
    """Un échec n'est retenu que _MISS_TTL_DAYS jours.

    ⚠ AVANT LE 2026-10-16 UN ÉCHEC ÉTAIT GARDÉ POUR TOUJOURS : 701 noms sur 1 563 figés à « aucun
      domaine », dont Verisure, Ceva, Capgemini Sogeti, Jimini AI — que Clearbit connaît. Un jour
      où l'API répondait mal suffisait à condamner une entreprise. Les anciens `None` du cache
      principal, sans date, sont donc retentés une fois puis datés ici."""
    try:
        ts = json.loads(_MISS_PATH.read_text()).get(key)
    except Exception:
        return False
    return bool(ts) and (time.time() - ts) < _MISS_TTL_DAYS * 86400


def _note_miss(key: str) -> None:
    try:
        with _LOCK:
            try:
                d = json.loads(_MISS_PATH.read_text())
            except Exception:
                d = {}
            d[key] = time.time()
            tmp = _MISS_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False))
            os.replace(tmp, _MISS_PATH)
    except Exception:
        pass


def _clean_name(name: str) -> str:
    """Le nom tel qu'un annuaire le connaît : sans forme juridique, parenthèse ni « Siège de ».

    Clearbit ne rend RIEN pour « Verisure SAS » et rend verisure.fr pour « Verisure »."""
    s = re.sub(r"\([^)]*\)", " ", name or "")
    s = re.sub(r"(?i)^\s*si[eè]ge\s+(?:de\s+l'|de\s+la\s+|du\s+|de\s+)", "", s)
    s = re.sub(r"(?i)(?<![a-z0-9])(?:sasu|sas|sarl|s\.a\.|sa|b\.v\.|bv|gmbh|ltd|inc|llc|plc|se)"
               r"(?![a-z0-9])\.?", " ", s)
    return re.sub(r"\s+", " ", s).strip(" -,&")


def _clearbit(name: str) -> list[dict]:
    url = CLEARBIT_URL + urllib.parse.quote(name)
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.load(r)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _confident(name: str, cand: dict) -> bool:
    """True only when we're confident this domain is THIS company (precision over recall).

    Accept when the domain root equals the company slug (e.g. trustpair → trustpair.fr),
    or the autocomplete name matches exactly on a generic/FR TLD. Reject foreign-country
    TLDs outright — Clearbit often returns a same-name company in another country.
    """
    dom = (cand.get("domain") or "").lower()
    if not dom or "." not in dom:
        return False
    root = dom.split(".")[0]
    tld = dom.rsplit(".", 1)[-1]
    if tld in _FOREIGN_TLDS:
        return False
    if root.replace("-", "") == _slug(name):        # vinci-concessions.com = « VINCI Concessions »
        return True
    if _norm(cand.get("name", "")) == _norm(name) and tld in _GOOD_TLDS:
        return True
    return False


def _score(name: str, cand: dict) -> int:
    """Higher = more likely the same company. Combines name match + TLD preference."""
    n = _norm(name)
    cn = _norm(cand.get("name", ""))
    dom = (cand.get("domain") or "").lower()
    if not dom or "." not in dom:
        return -1
    root = dom.split(".")[0]
    tld = dom.rsplit(".", 1)[-1]
    s = 0
    if cn and cn == n:
        s += 100
    elif cn and (cn.startswith(n) or n.startswith(cn)):
        s += 55
    nt, ct = set(n.split()), set(cn.split())
    s += 12 * len(nt & ct)
    ns = _slug(name)
    root = root.replace("-", "")
    if ns and (ns in root or root in ns):
        s += 45
    s += _TLD_SCORE.get(tld, 0)
    return s


def resolve_domain(name: str, min_score: int = 25, use_cache: bool = True,
                   verify_mx: bool = True) -> str | None:
    """Return the best-guess real email domain for a company name, or None.

    Picks the highest-scoring Clearbit suggestion above `min_score`; if `verify_mx`,
    walks candidates in score order and returns the first whose domain has MX records.
    """
    if not name or not name.strip():
        return None
    key = _norm(name)
    cache = _load_cache() if use_cache else {}
    if use_cache and cache.get(key):
        return cache[key]
    if use_cache and key in cache and _miss_recent(key):
        return None

    # Precision gate first: keep only confident matches, then rank what survives.
    # Le nom BRUT puis le nom NETTOYÉ : « Verisure SAS » ne rend rien, « Verisure » si.
    confident = [c for c in _clearbit(name) if _confident(name, c)]
    propre = _clean_name(name)
    if not confident and propre and propre.lower() != name.strip().lower():
        confident = [c for c in _clearbit(propre) if _confident(propre, c)]
    ranked = sorted(((c, _score(name, c)) for c in confident),
                    key=lambda cs: cs[1], reverse=True)

    chosen: str | None = None
    if ranked:
        top_score = ranked[0][1]
        # The name match decides the winner; MX only disambiguates near-ties.
        near = [c for c, sc in ranked if sc >= top_score - 10]
        chosen = ranked[0][0]["domain"].lower()
        if verify_mx and len(near) > 1:
            try:
                from email_verify import check_mx
            except Exception:
                check_mx = None
            if check_mx is not None:
                for c in near:
                    if check_mx(c["domain"].lower())[0]:
                        chosen = c["domain"].lower()
                        break

    if use_cache:
        if chosen:
            _save_cache({key: chosen})
        else:
            _save_cache({key: None})
            _note_miss(key)
    return chosen


# ── AU-DELÀ DE CLEARBIT (2026-10-16) ───────────────────────────────────────────────────────
# Sa remarque : « he is not finding in many of the offers ». Mesuré sur ses 101 employeurs actifs :
# 40 SANS DOMAINE. Clearbit ne connaît pas la plupart des PME françaises (Nexpublica, Sterimed,
# Coriolis, la MAF…). Deux sources de plus, gratuites, dans cet ordre :
#   1. le domaine ÉCRIT DANS L'ANNONCE (une adresse « @verisure.fr », un « www.… ») ;
#   2. une RECHERCHE WEB (DuckDuckGo, puis Bing quand il se tait) — mesuré, elle rend maf.fr,
#      ceva.com, nexpublica.com, aglgroup.com, sterimedglobal.com, coriolis.com.
# ⚠ UNE RECHERCHE RENVOIE AUSSI N'IMPORTE QUOI (« W Conran Design » -> whatsapp.com). Un
#   candidat n'est gardé que si sa racine porte le NOM (le nom collé, un mot distinctif de 4
#   lettres ou plus, ou le sigle : maf = Mutuelle des Architectes Français), s'il a un serveur de
#   mail, et — dans recruiter — si son site CORROBORE l'annonce. Écrire au mauvais employeur
#   reste pire que ne rien trouver.
_ANNUAIRES = re.compile(
    r"(?:wikipedia|pappers|societe\.com|verif\.com|infogreffe|manageo|linkedin|indeed|"
    # « x.com » ANCRÉ (2026-10-29) : en simple sous-chaîne il rejetait fedex.com, groupe-x.com…
    r"welcometothejungle|hellowork|glassdoor|facebook|instagram|youtube|twitter|(?<![\w-])x\.com|"
    r"tiktok|whatsapp|apec|francetravail|pole-emploi|jobteaser|adzuna|meteojob|lefigaro|"
    r"lesechos|boursorama|crunchbase|bing\.|google\.|duckduckgo|annuaire|kompass|"
    r"cnil\.fr|gouv\.fr|labonnealternance|monster|cadremploi|talent\.com|jooble|"
    r"studyrama|letudiant|onisep|zoominfo|dnb\.com|bloomberg|mappy|pagesjaunes|"
    # Des sites d'emploi qui signent leurs annonces de leur PROPRE nom (2026-11-05) : le bouton
    # proposait la boîte « commercial@ » de Direct Emploi — la boîte commerciale d'un site d'annonces.
    r"directemploi|regionsjob|jobijoba|keljob|free-work)", re.I)
_MOTS_VIDES = {"de", "des", "du", "la", "le", "les", "l", "et", "en", "pour", "the", "of", "and",
               "groupe", "group", "france", "paris", "societe", "institut", "etudes", "services",
               "solutions", "international", "sas", "sa", "maintenance", "academy", "design",
               # Des mots de SECTEUR ou de LIEU : ils ne désignent aucune entreprise à eux seuls
               # (« mutuelle » validait harmonie-mutuelle.fr pour la MAF, « africa » africa.com).
               "africa", "europe", "global", "digital", "data", "tech", "consulting", "conseil",
               "mutuelle", "assurance", "assurances", "banque", "energie", "software",
               "logistics", "networks", "telecom", "systems", "systemes", "industrie", "sante",
               "animale", "infection", "control", "training", "safety", "media", "medias",
               "pages", "market", "abuse", "direct", "emploi", "recrutement", "jobs"}


_SUFFIXES_SIGLE = {"group", "groupe", "france", "fr", "sa", "sas", "corp", "global",
                   "international", "inc", "hq",
                   # mbda-systems.com = « MBDA » (2026-10-29) : le nom suivi de ce qu'il fait. Pas
                   # « logistics » : cevalogistics.com n'est PAS Ceva Santé Animale.
                   "systems", "system", "technologies", "technology", "tech", "labs", "lab",
                   "industries", "partners"}


def _racine(dom: str) -> str:
    """« eau.veolia.fr » -> « veolia » : le libellé juste avant le suffixe, sans tiret."""
    parts = dom.lower().removeprefix("www.").split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "gouv") and len(parts[-1]) == 2:
        parts = parts[:-1]
    return (parts[-2] if len(parts) >= 2 else parts[0]).replace("-", "")


def variants(name: str) -> list[str]:
    """« Pages Jaunes / Solocal » -> [le tout, « Pages Jaunes », « Solocal »] : un nom à
    séparateur désigne souvent deux noms d'une même entreprise (marque / société, groupe /
    filiale), et l'annuaire n'en connaît qu'un."""
    out = [name.strip()]
    for part in re.split(r"\s+[/|–-]\s+|\s*\|\s*|\s+/\s*|\s*/\s+", name or ""):
        part = part.strip()
        if len(part) >= 2 and part not in out:
            out.append(part)
    # « V02 GROUP » sur Adzuna pour VO2 Group (2026-11-04) : un zéro tapé à la place d'un O, à
    # côté d'une lettre. Clearbit, la recherche et la comparaison du domaine échouaient tous.
    for v in list(out):
        alt = re.sub(r"(?<=[A-Za-z])0|0(?=[A-Za-z])", lambda m: "O", v)
        if alt != v and alt not in out:
            out.append(alt)
    # « E.T.A.I. » : Hunter connaît « ETAI » (26 personnes) et rien sous la forme pointée.
    for v in list(out):
        alt = re.sub(r"\b((?:[A-Za-z]\.){2,}[A-Za-z]?)\.?", lambda m: m.group(1).replace(".", ""), v)
        if alt != v and alt not in out:
            out.append(alt)
    return out


def _etranger(dom: str) -> bool:
    return dom.rsplit(".", 1)[-1] in _FOREIGN_TLDS


def name_matches(dom: str, name: str) -> bool:
    """La racine du domaine porte-t-elle le nom de CETTE entreprise (ou d'une de ses parties) ?"""
    return any(_name_matches_one(dom, v) for v in variants(name))


def _name_matches_one(dom: str, name: str) -> bool:
    root = _racine(dom)
    if len(root) < 2:
        return False
    # justice.gouv.fr = « Ministère de la Justice » (2026-11-04) : le premier mot est
    # « Ministère », que rien ne porte. Sous .gouv.fr, espace réservé à l'État où un homonyme
    # n'existe pas, un libellé qui EST un mot du nom suffit (tresor.economie.gouv.fr pour la
    # Direction générale du Trésor).
    labels = dom.lower().removeprefix("www.").split(".")
    if labels[-2:] == ["gouv", "fr"] and len(labels) >= 3:
        mots = {m for m in re.split(r"[^a-z0-9]+", _norm_accents(name)) if len(m) >= 4}
        if any(l in mots for l in labels[:-2]):
            return True
    nom = _norm(_clean_name(name))
    colle = nom.replace(" ", "")
    if colle and len(colle) >= 2 and root.startswith(colle) and root[len(colle):] in _SUFFIXES_SIGLE:
        return True                                  # aglgroup.com = « AGL Groupe »
    if colle and (colle == root or (len(root) >= 4 and (colle.startswith(root) or colle in root)
                                     and min(len(root), len(colle)) / max(len(root), len(colle))
                                     > 0.6)):
        return True
    # ⚠ UN SEUL MOT DOIT FAIRE L'ESSENTIEL DE LA RACINE : sinon « mutuelle » valide
    #   harmonie-mutuelle.fr pour la MAF, « africa » africanews.com, et « ceva » cevalogistics.com
    #   — une AUTRE entreprise. Mesuré sur les faux positifs du 2026-10-16 : tous sous 0,6.
    # ⚠ ET C'EST LE PREMIER MOT DISTINCTIF, pas n'importe lequel : « VINCI Concessions » ne
    #   peut pas être concessions.com. Dans tous les cas justes mesurés (Veolia, Ceva, Sterimed,
    #   Coriolis, Mobilize) le domaine porte le PREMIER mot du nom.
    mots = [m for m in nom.split() if m not in _MOTS_VIDES][:1]
    # ⚠ UN NOM À TRAIT D'UNION EST UN SEUL NOM (2026-11-05) : « Free-Work » validait free.fr —
    #   le fournisseur d'accès — parce que son premier fragment, « free », faisait toute la racine.
    premier = (re.sub(r"[^a-z0-9 -]+", " ", _norm_accents(_clean_name(name))).split() or [""])[0]
    if "-" in premier.strip("-"):
        mots = [premier.replace("-", "")]
    if any(len(m) >= 4 and m in root and len(m) / len(root) > 0.6 for m in mots):
        return True
    if any(len(m) >= 4 and root.startswith(m) and root[len(m):] in _SUFFIXES_SIGLE for m in mots):
        return True                                  # sterimedglobal.com = « Sterimed … »
    # msc.com = « MSC Mediterranean Shipping Company » (2026-10-29) : un premier mot de TROIS
    # lettres qui EST la racine. L'égalité exacte suffit là où l'inclusion ne suffirait pas.
    if any(len(m) == 3 and root == m for m in mots):
        return True
    articles = {"de", "des", "du", "la", "le", "l", "et"}
    sigles = {"".join(m[0] for m in nom.split() if m not in articles)}
    # gpm.fr = « Groupe Pasteur Mutualité » : _norm retire « groupe » du nom, donc le sigle
    # perdait son G et cherchait « pm ». Le sigle se lit aussi sur le nom COMPLET.
    brut = re.sub(r"[^a-z0-9 ]+", " ", _norm_accents(_clean_name(name))).split()
    sigles.add("".join(m[0] for m in brut if m not in articles))
    for sigle in sigles:
        if len(sigle) < 2:
            continue
        # aglgroup.com = « Africa Global Logistics » : le sigle, plus un suffixe de groupe.
        if root == sigle or (root.startswith(sigle) and root[len(sigle):] in _SUFFIXES_SIGLE):
            return True
    return False


def _norm_accents(s: str) -> str:
    import unicodedata
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def strong_name_match(dom: str, name: str) -> bool:
    """La racine du domaine EST le nom (shiseido.com, stationf.co, mbda-systems.com).

    Plus strict que name_matches — ni sigle, ni « un des mots » — parce qu'il sert à accepter un
    site dont la page d'accueil ne parle pas du poste : Shiseido vend des crèmes sur shiseido.com,
    son annonce parle de tableaux de bord, et le recouvrement tombait à 1,7 %. L'entreprise était
    refusée comme « une autre du même nom » (2026-10-29, avec STATION F et MBDA).
    """
    root = _racine(dom)
    for v in variants(name):
        colle = _norm(_clean_name(v)).replace(" ", "")
        if len(colle) >= 4 and (root == colle or (root.startswith(colle)
                                                   and root[len(colle):] in _SUFFIXES_SIGLE)):
            return True
    return False


def _annuaire(dom: str, name: str) -> bool:
    """Un annuaire, un board ou un réseau social — sauf le site .gouv.fr de l'employeur public
    lui-même : `gouv.fr` est filtré parce que les annonces citent travail-emploi.gouv.fr, mais
    pour le Ministère de la Justice, justice.gouv.fr EST l'employeur."""
    if not _ANNUAIRES.search(dom):
        return False
    return not (dom.endswith(".gouv.fr") and name_matches(dom, name))


def posting_domains(name: str, posting: str) -> list[str]:
    """Les domaines écrits dans l'annonce qui portent le nom de l'entreprise."""
    vus = []
    for a, b in re.findall(r"(?:https?://)?(?:www\.)?((?:[a-z0-9-]+\.)+[a-z]{2,6})\b|"
                           r"@((?:[a-z0-9-]+\.)+[a-z]{2,6})\b", (posting or "").lower()):
        d = (a or b).strip(".")
        if d and not _annuaire(d, name) and name_matches(d, name) and d not in vus:
            vus.append(d)
    return vus


def _base(host: str) -> str:
    """careers.vo2-group.com -> vo2-group.com ; justice.gouv.fr et x.co.uk gardent un niveau."""
    parts = host.lower().removeprefix("www.").split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "gouv", "ac", "org") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


# Liens d'une page d'offre qui ne désignent jamais l'employeur : réseaux, polices, mesure
# d'audience, consentement, CDN.
_BRUIT = re.compile(r"(?:google|gstatic|googleapis|facebook|fbcdn|twitter|twimg|linkedin|licdn|"
                    r"instagram|youtube|tiktok|pinterest|apple|microsoft|cloudflare|jsdelivr|"
                    r"unpkg|jquery|doubleclick|hotjar|didomi|axeptio|onetrust|cookie|schema\.org|"
                    r"w3\.org|gravatar|wp\.com|wordpress|sentry|segment|typekit|fontawesome|"
                    r"criteo|addthis|sharethis|prismic|cloudfront|amazonaws|akamai|hubspot|"
                    r"intercom|zendesk|recaptcha|gtm|matomo|piwik|mailchimp|calendly|seiza)", re.I)


def page_domains(name: str, url: str, posting: str = "") -> list[str]:
    """Les sites que la PAGE DE L'OFFRE relie et qui portent le nom de l'employeur.

    ⚠ LA PREUVE LA PLUS DIRECTE, ET PERSONNE NE LA LISAIT (2026-11-04). La page makesense de
      l'offre HOLIS relie holis.earth ; Clearbit ne connaît pas HOLIS et la recherche web ce
      jour-là n'a rien rendu, donc « aucun domaine trouvé ». Un board relie souvent le site de
      l'employeur, et c'est l'employeur qui a fourni le lien.
    Welcome to the Jungle sert une coquille JavaScript, mais son API publique donne le site
    (`media_website_url`) à partir du slug de l'entreprise dans l'adresse de l'offre."""
    if not url or not url.startswith("http"):
        return []
    noms = [name] + [n for n, _ in employer_names(posting, name)]
    hote = urllib.parse.urlparse(url).netloc.lower().removeprefix("www.")
    liens: list[str] = []
    slug = re.search(r"welcometothejungle\.com/[a-z]{2}/companies/([^/?#]+)", url)
    if slug:
        try:
            req = urllib.request.Request(
                "https://api.welcometothejungle.com/api/v1/organizations/" + slug.group(1),
                headers={"User-Agent": _UA, "Accept": "application/json"})
            org = json.loads(urllib.request.urlopen(req, timeout=12).read()).get("organization") or {}
            if org.get("media_website_url"):
                liens.append(org["media_website_url"])
        except Exception:
            pass
    else:
        try:
            import descriptions
            page = descriptions._get(url)
        except Exception:
            page = ""
        liens += re.findall(r"""(?:href|content)=["'](https?://[^"'\s>]+)""", page or "")
    vus: list[str] = []
    for lien in liens:
        hote_lien = urllib.parse.urlparse(lien).netloc.lower().split(":")[0]
        if not hote_lien or "." not in hote_lien:
            continue
        d = _base(hote_lien)
        if d == _base(hote) or d in vus or _BRUIT.search(d) or _etranger(d):
            continue
        if any(not _annuaire(d, n) and name_matches(d, n) for n in noms):
            vus.append(d)
    return vus[:3]


def constructed_domains(name: str, mx: bool = True) -> list[str]:
    """etai.fr pour « E.T.A.I. », vo2-group.com pour « VO2 Group » : le nom écrit en domaine.

    ⚠ UNE SUPPOSITION, PAS UNE PREUVE (2026-11-04). Ni Clearbit ni la recherche ne
      connaissaient E.T.A.I. ou VO2 Group, et leurs domaines existaient pourtant. Un domaine
      construit peut appartenir à un homonyme : l'appelant (recruiter) ne le garde QUE si sa
      page corrobore l'annonce ET porte le nom — jamais au bénéfice du doute.
    Noms courts seulement (trois mots au plus) : un nom long ne s'écrit pas en domaine."""
    slugs: list[str] = []
    for v in variants(name)[:4]:
        mots = [m for m in re.findall(r"[a-z0-9]+", _norm_accents(_clean_name(v)))
                if m not in ("de", "des", "du", "la", "le", "les", "l", "et", "d")]
        if mots and all(len(m) == 1 for m in mots):      # « E.T.A.I. » est UN mot : etai
            mots = ["".join(mots)]
        if not mots or len(mots) > 3:
            continue
        colle = "".join(mots)
        formes = [colle]
        if len(mots) > 1:
            formes.append("-".join(mots))
        if len(mots) > 1 and mots[-1] in ("group", "groupe"):
            formes.append("".join(mots[:-1]))
        for f in formes:
            if len(f) >= 3 and f not in slugs:
                slugs.append(f)
    # .fr et .com d'abord : c'est là que sont les employeurs français ; .io/.ai/.eu ensuite.
    cands = [f"{s}.{tld}" for tld in ("fr", "com") for s in slugs[:6]] + \
            [f"{s}.{tld}" for tld in ("io", "ai", "eu") for s in slugs[:6]]
    if not mx:
        return cands
    from concurrent.futures import ThreadPoolExecutor
    # ⚠ UN VRAI MX, ET VITE. check_mx accepte un domaine qui se RÉSOUT sans MX (c'est utile pour
    #   une adresse connue) et attend les délais par défaut de dig : 70 s mesurées pour les
    #   trente formes de « V02 GROUP », dont beaucoup de domaines parqués chez un registraire.
    with ThreadPoolExecutor(max_workers=10) as pool:
        actifs = [d for d, ok in zip(cands, pool.map(_mx_strict, cands)) if ok]
    # Et la page d'accueil doit NOMMER l'entreprise : un domaine parqué ou un homonyme qui ne la
    # cite pas n'est même pas proposé (la corroboration de recruiter passe ensuite).
    noms = {m for v in variants(name)[:4]
            for m in [re.sub(r"[^a-z0-9]", "", _norm_accents(_clean_name(v)).split(" ")[0])] if m}
    def nomme(d: str) -> str:
        """Le domaine à proposer ('' si la page ne nomme pas l'entreprise). ⚠ vo2-group.fr
        redirige vers vo2-group.com, où Hunter connaît 188 personnes contre 0 : quand la
        redirection mène à un domaine qui porte aussi le nom, c'est lui qu'on propose."""
        try:
            import descriptions
            req = urllib.request.Request("https://" + d, headers={"User-Agent": _UA,
                                                                  "Accept-Language": "fr-FR,fr"})
            with urllib.request.urlopen(req, timeout=10) as r:
                final = _base(urllib.parse.urlparse(r.geturl()).netloc or d)
                brut = r.read(600_000).decode("utf-8", "replace")
            page = _norm_accents(descriptions._page_text(brut))
        except Exception:
            return ""
        mots = set(re.findall(r"[a-z0-9]+", page))
        compact = re.sub(r"[^a-z0-9]", "", page)
        if not any(n in mots or (len(n) >= 5 and n in compact) for n in noms):
            return ""
        return final if final != d and name_matches(final, name) else d
    with ThreadPoolExecutor(max_workers=6) as pool:
        trouves = list(pool.map(nomme, actifs[:8]))
    bons: list[str] = []
    for d in trouves:
        if d and d not in bons:
            bons.append(d)
    return bons[:3]


def _mx_strict(domain: str) -> bool:
    import shutil
    import subprocess
    if shutil.which("dig"):
        try:
            r = subprocess.run(["dig", "+short", "+time=2", "+tries=1", "MX", domain],
                               capture_output=True, text=True, timeout=5)
            return any(l.strip() and not l.startswith(";") for l in r.stdout.splitlines())
        except Exception:
            return False
    try:
        from email_verify import check_mx
        ok, hote = check_mx(domain)
        return bool(ok and hote)
    except Exception:
        return False


def _recherche(q: str) -> list[str]:
    """Les domaines des premiers résultats : DuckDuckGo, puis Bing s'il ne rend rien."""
    import html as _html
    hdr = {"User-Agent": _UA, "Accept-Language": "fr-FR,fr;q=0.9"}
    out: list[str] = []
    try:
        req = urllib.request.Request("https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(q),
                                     headers=hdr)
        h = urllib.request.urlopen(req, timeout=12).read().decode("utf-8", "replace")
        out = [urllib.parse.urlparse(urllib.parse.unquote(u)).netloc
               for u in re.findall(r'uddg=([^&"]+)', h)]
    except Exception:
        out = []
    # La version « lite » de DuckDuckGo répond quand la version html sert une page vide (mesuré
    # le 2026-11-04 : html vide pour E.T.A.I., lite rendait le groupe Infopro Digital).
    if not out:
        try:
            req = urllib.request.Request("https://lite.duckduckgo.com/lite/?q=" + urllib.parse.quote(q),
                                         headers=hdr)
            h = urllib.request.urlopen(req, timeout=12).read().decode("utf-8", "replace")
            out = [urllib.parse.urlparse(urllib.parse.unquote(u)).netloc
                   for u in re.findall(r'uddg=([^&"]+)', h)]
        except Exception:
            out = []
    if not out:
        try:
            req = urllib.request.Request(
                "https://www.bing.com/search?setlang=fr&cc=FR&q=" + urllib.parse.quote(q), headers=hdr)
            h = urllib.request.urlopen(req, timeout=12).read().decode("utf-8", "replace")
            # Bing enveloppe ses liens dans sa propre redirection : on lit l'adresse AFFICHÉE.
            for c in re.findall(r"<cite[^>]*>(.*?)</cite>", h, re.S):
                t = re.sub(r"<[^>]+>", "", _html.unescape(c)).strip()
                t = re.sub(r"^https?://", "", t).split("/")[0].split(" ")[0].split("›")[0]
                out.append(t.strip())
        except Exception:
            pass
    return [d.lower().removeprefix("www.") for d in out if d and "." in d][:8]


def web_domains(name: str) -> list[str]:
    """Les sites officiels probables d'après une recherche web, filtrés par le nom."""
    vus: list[str] = []
    trouves = _recherche(f"{_clean_name(name)} site officiel")
    if not any(name_matches(d, name) and not _annuaire(d, name) for d in trouves):
        time.sleep(1.0)
        # le nom seul, ou sa seconde partie (« SFR - Altice France » -> « Altice France »)
        autre = variants(name)[-1] if len(variants(name)) > 1 else name
        trouves += _recherche(_clean_name(autre))
    for d in trouves:
        if _annuaire(d, name) or _etranger(d) or not name_matches(d, name):
            continue
        # Le domaine d'e-mail est le domaine racine : eau.veolia.fr -> veolia.fr.
        parts = d.split(".")
        base = ".".join(parts[-3:]) if len(parts) >= 3 and parts[-2] in ("co", "com") else \
               ".".join(parts[-2:])
        if base not in vus:
            vus.append(base)
    return vus


# ── LE NOM QUE L'ANNONCE DONNE, QUAND LE BOARD EN AFFICHE UN AUTRE (2026-10-16) ─────────────
# « INFORMATIQUE GRAPHISME ENERGETIQUE – I.G.E. » sur France Travail / La Bonne Alternance, et
# l'annonce : « Rejoignez Etap, une société du groupe Schneider Electric ». Le board montre la
# RAISON SOCIALE ; l'annonce dit la MARQUE, celle qui a un site et des recruteurs. Pareil pour
# « W Conran Design » (une agence de Havas) et les offres publiées SOUS le nom d'OpenClassrooms
# pour le compte d'un employeur nommé dans le texte. Sa remarque : « it keeps doing me this ».
_NOM_PROPRE = r"([A-Z][\w&’'.-]*[A-Za-z0-9](?:[ \t]+(?:[A-Z][\w&’'.-]*[A-Za-z0-9]|&)){0,3})"
_PATRONS_EMPLOYEUR = [
    r"\bRejoi(?:ns|gnez)(?:-nous)?[ \t]+(?:l['’]équipe[ \t]+(?:de[ \t]+|d['’])?)?" + _NOM_PROPRE,
    r"\bChez[ \t]+" + _NOM_PROPRE + r"[ \t]*,",
    r"\b(?:À propos de|A propos de|About)[ \t]+" + _NOM_PROPRE,
    r"(?:^|[.!?][ \t]+)" + _NOM_PROPRE + r"[ \t]+(?:recrute|est (?:un|une|le|la|l['’])[ \t]|conçoit|"
    r"développe|accompagne|propose|édite)",
]
_PATRON_GROUPE = r"\b(?:du groupe|filiale (?:du groupe |de ))[ \t]*" + _NOM_PROPRE
_PAS_UN_NOM = {"nous", "vous", "notre", "votre", "le", "la", "les", "l", "alternance", "paris",
               "france", "au", "en", "dans", "rejoignez", "ce", "cette", "il", "elle", "on", "tu",
               "qui", "quel", "quelle", "pour", "description", "missions", "mission", "profil",
               "poste", "entreprise", "société", "groupe", "data", "ia", "contact", "politique",
               "mentions", "facebook", "linkedin", "cadremploi", "indeed", "l'équipe", "équipe",
               "votre", "nos", "ses", "leur", "un", "une", "des", "avec", "sur", "et"}


def employer_names(posting: str, board_name: str = "") -> list[tuple[str, str]]:
    """[(nom, nature)] des employeurs NOMMÉS dans l'annonce : « marque » puis « groupe »."""
    texte = (posting or "")[:4000]
    connu = _norm(_clean_name(board_name))
    out: list[tuple[str, str]] = []
    for patrons, nature in ((_PATRONS_EMPLOYEUR, "marque"), ([_PATRON_GROUPE], "groupe")):
        for p in patrons:
            for m in re.finditer(p, texte):
                n = m.group(1).strip(" .,'’-&")
                if len(n) < 2 or n.split()[0].lower().strip("'’") in _PAS_UN_NOM:
                    continue
                if _norm(n) == connu or any(_norm(n) == _norm(x) for x, _ in out):
                    continue
                out.append((n, nature))
    return out[:4]


CONSTRUIT = "construit depuis le nom"


def candidates_for(name: str, posting: str = "", mx: bool = True,
                   web: bool = True, cheap: bool = True,
                   job_url: str = "") -> list[tuple[str, str]]:
    """[(domaine, source)] du plus sûr au moins sûr, dédoublonnés, chacun avec un MX.

    L'appelant (recruiter) les CORROBORE contre l'annonce un par un : cette fonction propose,
    elle ne décide pas."""
    out: list[tuple[str, str]] = []

    def ajoute(d: str, src: str) -> None:
        d = (d or "").lower().strip().removeprefix("www.")
        if d and "." in d and all(d != x for x, _ in out):
            out.append((d, src))

    if cheap:
        for d in page_domains(name, job_url, posting):
            ajoute(d, "relié par la page de l'offre")
        for d in posting_domains(name, posting):
            ajoute(d, "écrit dans l'annonce")
        brut = (name or "").strip().lower()
        if re.fullmatch(r"[a-z0-9-]+\.(?:fr|com|io|ai|eu|co|net|org|tech|app)", brut):
            ajoute(brut, "le nom de l'entreprise est un domaine")     # « Qare.fr »
        for v in variants(name)[:3]:
            try:
                ajoute(resolve_domain(v) or "", "annuaire Clearbit")
            except Exception:
                pass
        out = [(d, s) for d, s in out if s == "écrit dans l'annonce" or not _etranger(d)]
        # En dernier parmi les sources rapides, et seulement si elles n'ont rien donné : un
        # domaine construit n'est qu'une supposition (recruiter exige qu'il soit corroboré).
        if not out:
            for d in constructed_domains(name, mx=mx):
                ajoute(d, CONSTRUIT)
    # La recherche web est la source LENTE (deux moteurs, une pause) : recruiter ne la demande
    # que quand les sources rapides n'ont rien donné qui corresponde à l'annonce.
    if web:
        for d in web_domains(name):
            ajoute(d, "recherche web du site officiel")
    if not mx:
        return out
    try:
        from email_verify import check_mx
    except Exception:
        return out
    return [(d, s) for d, s in out if check_mx(d)[0]]


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    name = argv[0]
    no_mx = "--no-mx" in argv
    dom = resolve_domain(name, verify_mx=not no_mx)
    if dom:
        print(dom)
        return 0
    print(f"(no domain resolved for {name!r})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
