"""Qui écrire dans une entreprise, et à quelle adresse — SANS Hunter (sa demande du 2026-11-02).

Quatre sources gratuites, de la plus sûre à la plus fragile :
  1. LE REGISTRE PUBLIC (recherche-entreprises.api.gouv.fr) : les dirigeants, avec leur fonction
     officielle. Dans une startup de 15 personnes, c'est le président qui signe une alternance.
  2. LE SITE de l'entreprise : les adresses qu'il PUBLIE (recruiter._emails_du_site) et les pages
     équipe.
  3. LA RECHERCHE WEB sur les profils LinkedIn publics (« Prénom Nom – Titre – Entreprise »),
     lue dans les titres de résultats, jamais en se connectant à LinkedIn.
  4. LE FORMAT DES ADRESSES, appris d'une adresse PERSONNELLE réellement publiée par l'entreprise.

⚠ UNE ADRESSE DEVINÉE SANS PREUVE N'EST PAS ENVOYÉE. Les 55 rebonds d'août 2026 venaient
  d'adresses supposées ; un rebond abîme la boîte qui porte AUSSI ses candidatures. Sans format
  appris, on écrit à l'adresse publiée (contact@…) « à l'attention de » la bonne personne.

    python people_finder.py "datacraft" datacraft.paris
"""
from __future__ import annotations

import html
import json
import re
import sys
import unicodedata
import urllib.parse
import urllib.request

_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/124.0 Safari/537.36")


def _get(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept-Language": "fr-FR,fr"})
    return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")


def _plain(s: str) -> str:
    t = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in t if not unicodedata.combining(c)).lower()


def register(company: str, city_hint: str = "paris") -> dict:
    """Le registre public : raison sociale, effectif, siège, dirigeants (prénom, nom, qualité)."""
    try:
        d = json.loads(_get("https://recherche-entreprises.api.gouv.fr/search?per_page=10&q="
                            + urllib.parse.quote(company)))
    except Exception as exc:
        return {"error": str(exc)}
    want = _plain(company)
    best = None
    for r in d.get("results") or []:
        nom = _plain(r.get("nom_complet") or "")
        adr = _plain((r.get("siege") or {}).get("adresse") or "")
        s = (3 if want == nom.split(" (")[0].strip() else 2 if want in nom else 0)
        s += 1 if city_hint and city_hint in adr else 0
        s += 1 if r.get("etat_administratif") == "A" else 0
        if s >= 2 and (best is None or s > best[0]):
            best = (s, r)
    if not best:
        return {}
    r = best[1]
    # « Zerbib-Attal (Zerbib) » : le nom d'usage entre parenthèses n'appartient pas au nom.
    gens = [{"first": (x.get("prenoms") or "").split()[0].title(),
             "last": re.sub(r"\s*\(.*?\)", "", x.get("nom") or "").strip().title(),
             "title": x.get("qualite") or ""}
            for x in r.get("dirigeants") or [] if x.get("nom") and x.get("prenoms")]
    return {"name": r.get("nom_complet"), "siren": r.get("siren"),
            "employees_band": r.get("tranche_effectif_salarie"),
            "address": (r.get("siege") or {}).get("adresse"), "naf": r.get("activite_principale"),
            "people": gens}


def site_emails(domain: str, company: str) -> list[str]:
    try:
        import recruiter
        return recruiter._emails_du_site(domain, company)
    except Exception:
        return []


_LI_TITLE = re.compile(r"^(?P<name>[A-ZÀ-Ý][\w'’.-]+(?: [A-ZÀ-Ý][\w'’.-]+){1,3})\s*[-–—|]\s*"
                       r"(?P<title>[^|]{3,120}?)(?:\s*[-–—|]\s*(?P<org>[^|]{2,60}))?\s*(?:\|\s*LinkedIn)?$")


def linkedin_people(company: str, extra: str = "") -> list[dict]:
    """Profils publics trouvés par la recherche web : nom, titre, entreprise affichée."""
    q = f'site:linkedin.com/in "{company}" {extra}'.strip()
    out, vus = [], set()
    pages = []
    for url in ("https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(q),
                "https://www.bing.com/search?setlang=fr&cc=FR&q=" + urllib.parse.quote(q)):
        try:
            pages.append(_get(url))
        except Exception:
            continue
    for h in pages:
        titres = re.findall(r'class="result__a"[^>]*>(.*?)</a>', h, re.S) \
            + re.findall(r"<h2[^>]*>\s*<a[^>]*>(.*?)</a>", h, re.S)
        for t in titres:
            t = html.unescape(re.sub(r"<[^>]+>", "", t)).strip()
            m = _LI_TITLE.match(t)
            if not m:
                continue
            nom = m.group("name").strip()
            org = (m.group("org") or "").strip()
            titre = m.group("title").strip()
            blob = _plain(f"{titre} {org}")
            if _plain(company) not in blob or nom in vus:
                continue
            vus.add(nom)
            out.append({"name": nom, "title": titre, "org": org, "source": "recherche web LinkedIn"})
    return out


def search(q: str, n: int = 8) -> list[tuple[str, str]]:
    """(titre, extrait) des premiers résultats DuckDuckGo — Bing quand il se tait."""
    out: list[tuple[str, str]] = []
    try:
        h = _get("https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(q))
        titres = re.findall(r'class="result__a"[^>]*>(.*?)</a>', h, re.S)
        extraits = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', h, re.S)
        out = list(zip(titres, extraits + [""] * len(titres)))
    except Exception:
        out = []
    if not out:
        try:
            h = _get("https://www.bing.com/search?setlang=fr&cc=FR&q=" + urllib.parse.quote(q))
            for bloc in re.findall(r'<li class="b_algo".*?</li>', h, re.S):
                t = re.search(r"<h2[^>]*>(.*?)</h2>", bloc, re.S)
                s = re.search(r"<p[^>]*>(.*?)</p>", bloc, re.S)
                out.append((t.group(1) if t else "", s.group(1) if s else ""))
        except Exception:
            pass
    clean = lambda x: html.unescape(re.sub(r"<[^>]+>", "", x or "")).strip()
    return [(clean(t), clean(s)) for t, s in out][:n]


def web_emails(domain: str) -> list[str]:
    """Les adresses du domaine que le web montre (annuaires, communiqués, PDF). C'est ainsi que
    l'adresse d'une associée de datacraft a été trouvée, et avec elle le format de toute l'équipe."""
    vus = []
    for q in (f'"@{domain}"', f'"@{domain}" contact', f'"{domain}" email'):
        for t, s in search(q):
            for e in re.findall(r"[\w.+-]+@" + re.escape(domain), f"{t} {s}", re.I):
                if e.lower() not in vus:
                    vus.append(e.lower())
    return vus


def homepage(domain: str) -> str:
    try:
        t = _get(f"https://{domain}", timeout=12)
    except Exception:
        try:
            t = _get(f"https://www.{domain}", timeout=12)
        except Exception:
            return ""
    t = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", t)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"(?s)<[^>]+>", " ", t))).strip()


def domain_for(company: str, about: str = "") -> list[dict]:
    """Les domaines candidats, chacun avec ce que dit sa page d'accueil : on choisit celui qui
    parle de CETTE entreprise (datacraftagency.com était une agence marketing, pas le club)."""
    import company_resolver as C
    cands = []
    for d in [C.resolve_domain(company)] + C.web_domains(company):
        if d and d not in cands and not re.search(r"linkedin|welcometothejungle|indeed|"
                                                    r"glassdoor|facebook|wikipedia|societe\.com|"
                                                    r"pappers|youtube|twitter|x\.com", d):
            cands.append(d)
    mots = {w for w in re.findall(r"[a-zà-ÿ]{5,}", _plain(about))} - {"notre", "votre", "nous"}
    out = []
    for d in cands[:5]:
        page = homepage(d)
        low = _plain(page)
        nom = _plain(company).split()[0] if company else ""
        commun = len({w for w in re.findall(r"[a-z]{5,}", low)} & mots)
        out.append({"domain": d, "chars": len(page), "names_company": bool(nom and nom in low),
                    "common_words": commun, "head": page[:160]})
    return sorted(out, key=lambda x: (-x["names_company"], -x["common_words"]))


def _forms(first: str, last: str) -> dict[str, str]:
    f, l = _plain(first).replace(" ", "-"), _plain(last).replace(" ", "")
    f = re.sub(r"[^a-z-]", "", f)
    l = re.sub(r"[^a-z]", "", l)
    return {"prenom.nom": f"{f}.{l}", "p.nom": f"{f[:1]}.{l}", "prenom": f, "pnom": f"{f[:1]}{l}",
            "prenomnom": f"{f}{l}", "nom": l, "prenom_nom": f"{f}_{l}", "nom.prenom": f"{l}.{f}"}


def learn_pattern(emails: list[str], people: list[dict], domain: str) -> str:
    """Le format d'adresse, appris d'une adresse PERSONNELLE publiée qui correspond à une personne
    connue. Rien de deviné : sans correspondance, renvoie ''."""
    locaux = {e.split("@")[0].lower() for e in emails if e.lower().endswith("@" + domain)}
    for p in people:
        for nom, forme in _forms(p.get("first", ""), p.get("last", "")).items():
            if forme and forme in locaux:
                return nom
    return ""


def address(person: dict, pattern: str, domain: str) -> str:
    return f"{_forms(person['first'], person['last'])[pattern]}@{domain}" if pattern else ""


def team_snippets(company: str, domain: str) -> list[str]:
    """Ce que les moteurs montrent de la page équipe : souvent « Prénom Nom Titre » à la suite."""
    out = []
    for q in (f"site:{domain} équipe OR team OR fondateur OR CEO OR CTO", f'"{company}" CEO CTO fondateur'):
        out += [f"{t} | {s}" for t, s in search(q, 5)]
    return out


def report(company: str, domain: str) -> dict:
    reg = register(company)
    emails = site_emails(domain, company) + [e for e in web_emails(domain)
                                             if e not in site_emails(domain, company)]
    web = linkedin_people(company)
    people = list(reg.get("people") or [])
    for w in web:
        parts = w["name"].split()
        people.append({"first": parts[0], "last": " ".join(parts[1:]), "title": w["title"],
                       "source": w["source"]})
    pat = learn_pattern(emails, people, domain)
    return {"company": company, "domain": domain, "register": reg, "emails_seen": emails,
            "web_people": web, "team": team_snippets(company, domain), "pattern": pat}


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        raise SystemExit(1)
    print(json.dumps(report(sys.argv[1], sys.argv[2]), ensure_ascii=False, indent=1))
