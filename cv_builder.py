"""
Build a role-adapted CV PDF from the LaTeX source.

Applies targeted substitutions to the .tex file based on the target role focus,
compiles with tectonic, and returns the output PDF path.

Usage:
  python cv_builder.py --lang fr --focus ai
  python cv_builder.py --lang en --focus backend --company "Craft AI"

Output is written to documents/CV_Zineb_Meftah_{LANG}_custom.pdf
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import unicodedata
import subprocess
import sys
import time
import uuid
from pathlib import Path

DOCUMENTS_DIR = Path(__file__).parent / "documents"

# Spacing factors tried in order until the content fits. 1.00 is the designed spacing; much
# below 0.80 the page looks cramped, so we refuse rather than keep shrinking — past that the
# CV genuinely has too much on it and a human has to decide what goes.
FIT_STEPS = (1.00, 0.94, 0.88, 0.82, 0.78)


_CVBLOCK_RE = re.compile(
    r"^% @cvblock (?P<attrs>[^\n]*)\n(?P<body>.*?)^% @endcvblock\n",
    re.S | re.M)


def cv_blocks(tex: str) -> list[dict]:
    """The droppable project/section blocks declared in the .tex, in document order.

    Each is marked `% @cvblock id=… rank=… focus=… [keep=1] … % @endcvblock`, where `focus` lists
    the role focuses the block actually sells and `rank` orders the sacrifice (higher goes first).
    `keep=1` pins a block that must survive any focus — the outreach agent is the flagship and is
    relevant to every role she targets.
    """
    out = []
    for m in _CVBLOCK_RE.finditer(tex):
        attrs = dict(kv.split("=", 1) for kv in m.group("attrs").split() if "=" in kv)
        out.append({
            "id": attrs.get("id", "?"),
            "rank": int(attrs.get("rank", "5")),
            "focus": {f.strip() for f in attrs.get("focus", "").split(",") if f.strip()},
            "keep": attrs.get("keep") == "1",
            "span": (m.start(), m.end()),
        })
    return out


# ---------------------------------------------------------------------------
# Offer-aware selection
# ---------------------------------------------------------------------------
# Zineb's standing instruction, 2026-09-19: everything chosen for a CV or a letter — which
# projects survive, which skills lead — exists to raise her chances on THAT offer.
#
# The boundary that makes this honest: this SELECTS AND ORDERS content she already has. It never
# adds a skill to match a posting. If a posting wants Spark and she has never used Spark, the
# right move is the one the AP-HP letter makes — say so — not to surface a keyword she cannot
# defend in the interview.
#
# Deterministic on purpose: no LLM call, so /daily-agent can rebuild an offer-tailored CV for a
# follow-up attachment at 23:00 on the VM without spending her Claude quota.

# Words that carry no signal about a job's content. Kept short: over-filtering costs recall, and
# a stray common word scores the same against every block so it cannot change the ranking.
_OFFER_STOP = set("""
the and for with you your our that this from are will have has les des une des aux par pour
vous nous notre votre dans sur est sont avec chez plus tous tout leur ses son sa de la le du
au en un et ou où qui que quoi dont ainsi afin entre sera seront été être avoir fait faire
poste offre mission missions profil equipe équipe travail entreprise société groupe stage
alternance alternant alternante apprenti apprentissage contrat mois ans année annee recherche
recherchons candidat candidate candidature h/f f/h paris france ile idf
""".split())


def offer_keywords(text: str) -> set[str]:
    """Technical vocabulary of a posting, lowercased and de-accented, for overlap scoring."""
    if not text:
        return set()
    flat = unicodedata.normalize("NFKD", text.lower())
    flat = "".join(c for c in flat if not unicodedata.combining(c))
    toks = re.findall(r"[a-z0-9][a-z0-9+#.]{2,}", flat)
    return {t.strip(".") for t in toks if t.strip(".") not in _OFFER_STOP and len(t.strip(".")) > 2}


# Commandes dont l'ARGUMENT n'est pas de la prose : un nom de couleur, une taille, une longueur.
# ⚠ `\textbf{...}` et `\href{url}{libellé}` n'en font PAS partie : leur contenu est du texte à
#   garder (le libellé pour href — l'URL est traitée à part).
_NON_PROSE = re.compile(
    r"\\(?:color|textcolor|definecolor|fontsize|selectfont|vspace|hspace|vgap|rule|setlength|"
    r"includegraphics|label|ref|pagestyle|arrayrulecolor)\s*(?:\{[^{}]*\})+")
_HREF_URL = re.compile(r"\\href\s*\{[^{}]*\}")


def strip_latex(src: str) -> str:
    r"""Prose from LaTeX source: commands and syntax removed, words kept, for keyword matching.

    ⚠ SUPPRIMER LA COMMANDE NE SUFFIT PAS, IL FAUT SUPPRIMER SON ARGUMENT quand celui-ci n'est
    pas du texte. `\color{mutedText}` perdait `\color` et gardait `mutedText`, qui devenait un
    mot ordinaire — apparu le jour où les étiquettes de compétences sont passées en gris, et
    visible nulle part sauf dans le message « leading with mutedText Web ». Or cette fonction
    alimente le classement des lignes de compétences, le choix des blocs à sacrifier ET le texte
    envoyé au modèle pour tailler un CV : un mot parasite s'y propage partout.
    L'URL d'un `\href` part aussi : elle n'apprend rien et ses fragments (github, com, https)
    polluaient le recouvrement avec l'annonce. Le LIBELLÉ, lui, est conservé.
    """
    out = _NON_PROSE.sub(" ", src)
    out = _HREF_URL.sub(" ", out)
    out = re.sub(r"\\[a-zA-Z]+\s*", " ", out)      # \cvItem, \textbf, ...
    return re.sub(r"[{}$~\\]", " ", out)


def _block_text(tex: str, block: dict) -> str:
    """The prose of one @cvblock. cv_blocks() reports a `span`, not a body, so slice it."""
    a, b = block["span"]
    return strip_latex(tex[a:b])


def relevance(tex: str, block: dict, keywords: set[str]) -> int:
    """How many of the offer's distinct keywords this block actually evidences."""
    if not keywords:
        return 0
    return len(keywords & offer_keywords(_block_text(tex, block)))



_SKILLS_RE = re.compile(r"^% @skills\n(?P<body>.*?)^% @endskills\n", re.S | re.M)


def reorder_skills(tex: str, keywords: set[str]) -> tuple[str, list[str]]:
    """Put the skill rows this employer asked about FIRST. Content is never changed.

    A recruiter reads the first line of a skills block and an ATS matches the whole of it, so the
    order costs nothing and the top line is free signal. Rows are the ones already written in the
    .tex between `% @skills` and `% @endskills`, one per line; this only sorts them, so nothing
    can be claimed here that she cannot defend.
    """
    m = _SKILLS_RE.search(tex)
    if not m or not keywords:
        return tex, []
    rows = [r for r in m.group("body").split("\\\\\n") if r.strip()]
    scored = sorted(rows, key=lambda r: -len(keywords & offer_keywords(strip_latex(r))))
    if scored == rows:
        return tex, []
    lead = strip_latex(scored[0]).split()[:2]
    return (tex[:m.start()] + "% @skills\n" + "\\\\\n".join(scored) + "\n% @endskills\n"
            + tex[m.end():]), lead


def drop_order(tex: str, focus: str, keywords: set[str] | None = None) -> list[dict]:
    """Which blocks to sacrifice first for THIS offer, worst candidate first.

    A CV is read against a specific role, so what to cut depends on the role — Zineb's own
    instruction ("depending on the offer you should drop or shorten"). Blocks marked `keep` are
    never offered up.

    When the posting's own text is available (`keywords`), a block that evidences more of what
    THIS employer asked for survives longer than one that does not. It is deliberately a
    TIEBREAK INSIDE the focus bucket, not a replacement for it: measured against real postings the
    overlap is only 0-2 keywords per block — the CV blocks are short, and French postings and an
    English-leaning stack rarely share vocabulary — so treating that as a stronger signal than the
    hand-declared `focus` would be over-reading noise. Focus first, then offer relevance, then
    `rank`. With no keywords the behaviour is exactly as before.

    Nothing is dropped unless the page genuinely overflows: this list is the ORDER of last
    resort, not a plan.
    """
    cands = [b for b in cv_blocks(tex) if not b["keep"]]
    kw = keywords or set()
    return sorted(cands, key=lambda b: (focus in b["focus"],
                                        relevance(tex, b, kw),
                                        -b["rank"]))



# ── Le plan du modèle ────────────────────────────────────────────────────────────────────
# Le CV était choisi par des règles : bucket `--focus`, puis chevauchement de mots-clés, puis
# `rank`. Mesuré sur de vraies annonces, ce chevauchement vaut 0 à 2 mots par bloc — les blocs
# sont courts et une annonce française partage peu de vocabulaire avec une stack anglophone.
# Un modèle LIT l'annonce et comprend qu'un poste « gouvernance des données » appelle le travail
# de corpus chez GE plutôt que le compilateur, ce qu'aucun compte de mots-clés ne dira.
#
# ⚠ IL CHOISIT, IL N'INVENTE PAS. Le plan ne porte que des ORDRES et des IDENTIFIANTS existants ;
#   le seul texte libre est le paragraphe de profil, et chaque terme technique qu'il contient
#   doit déjà figurer dans le CV ou dans about_me.txt, sinon le paragraphe d'origine est gardé.
#   C'est la même règle que pour la lettre : sélectionner et ordonner, jamais ajouter.

_PROFIL_RE = re.compile(r"(?P<head>% @profil\s*\n)(?P<body>.*?)(?P<tail>\n% @endprofil)", re.S)

# Un terme « technique » : acronyme, mot capitalisé en milieu de phrase, ou token à chiffres/
# ponctuation de code. C'est là que se logerait une invention (Kubernetes, Spark, Databricks).
_TECHY = re.compile(r"\b([A-Z][A-Za-z0-9+#.]{1,}|[A-Za-z]+[0-9+#][A-Za-z0-9+#.]*)\b")


# about_me.txt NOMME ces outils — pour interdire de les revendiquer (« pas de Kubernetes, pas de
# Terraform, pas de Databricks, pas de Django »). Les chercher dans le fichier les faisait donc
# entrer dans le vocabulaire AUTORISÉ, exactement à l'envers de ce que la consigne dit.
# « tableau » est retiré ICI AUSSI : c'est d'abord le mot français de « tableau de bord », et
# le garder faisait refuser une phrase parfaitement vraie sur ses restitutions. Le produit BI du
# même nom reste couvert par la consigne du prompt, qui interdit de revendiquer un outil absent
# de son dossier — un faux refus, lui, coûte à chaque génération.
# ⚠ LA LISTE CODÉE EN DUR A ÉTÉ SUPPRIMÉE (2026-10-06, sa demande). Treize technologies y
# étaient bloquées, et en vérifiant leur origine j'ai dû me corriger : c'est MOI qui les y avais
# mises le 2026-09-23, par analogie, puis présenté ce choix comme le sien. Seules Kubernetes,
# Terraform, Databricks et Django avaient été nommées dans son dossier — lignes qui n'y sont
# d'ailleurs plus — et Power BI venait d'une annonce Air France précise.
# CE QUI LA REMPLACE EST DÉDUIT DE SES PREUVES, pas typé à la main : une technologie demandée
# par l'annonce entre si elle a DÉJÀ quelque chose d'attesté dans la MÊME FAMILLE. Si elle n'a
# rien du tout dans cette famille, c'est le cas « évidemment pas à moi », et il tombe tout seul.
# Sa consigne : « quand c'est évident que je ne la connais pas, ne dis pas que je la connais,
# pour que le recruteur ne me classe pas en drapeau rouge — on ne cherche pas toute la liste de
# l'offre, on cherche le plus possible ».
# ══ CE QU'ELLE APPREND EN MASTER COMPTE COMME ACQUIS ════════════════════════════════════════
# Sa décision du 2026-10-06 : « tout ce que je vais apprendre pendant mon master, traite-le comme
# si je l'avais déjà, comme Spark ».
#
# ⚠ ÇA RENVERSE UNE RÈGLE QU'ELLE AVAIT POSÉE LE MATIN MÊME (« Au programme », jamais une
#   compétence détenue). Ce qui le rend tenable : le CV AFFICHE la ligne « Au programme », donc
#   un recruteur qui interroge obtient une réponse vraie — « c'est au programme de mon M1, je
#   l'aborde cette année ». Sans cette ligne, la revendication deviendrait indéfendable.
#
# LES MODULES VIENNENT DE LA FICHE OFFICIELLE du CFA (`Fiche_Formation_M12 MLSD_20260116.pdf`,
# M1 474 h / M2 453 h), pas d'une liste écrite de mémoire. Ils apportent une PREUVE DE FAMILLE :
# « Big Data Analytics » et « Big Data » rendent Spark, Hadoop, Hive et Kafka plausibles ;
# « Cloud Computing » le cloud ; « Technologies de Conteneurisation » les conteneurs ;
# « Packaging » le MLOps. Les familles qu'aucun module ne couvre — orchestration (Airflow),
# entrepôts (Snowflake, Databricks), BI (Power BI), observabilité (Grafana) — restent fermées.
_CURRICULUM = {
    # M1
    "python", "r", "programmation distribuee", "statistique", "probabilites", "optimisation",
    "reconnaissance des formes", "apprentissage supervise", "dimensionality reduction",
    "time series", "cloud computing", "conteneurisation", "big data analytics", "clustering",
    "text mining", "nlp", "deep learning", "programmation web",
    # M2
    "classification non supervisee", "finite mixture models", "recommender systems",
    "apprentissage par renforcement", "reinforcement learning", "fouille de donnees temporelles",
    "graph learning", "data embedding", "generative ia", "ia generative", "big data", "packaging",
    # ⚠ COMPLÉTÉ LE 2026-10-16 depuis les TROIS sources officielles, pas de mémoire (sa demande :
    #   « verify so well … all those that I will learn in the M1 and M2 »). La fiche CFA seule en
    #   oubliait : le catalogue de l'université (odf.u-paris.fr, parcours JT5O2SLA) ajoute
    #   « IA pour l'écologie et la santé », « Mixture models », « Factorisation and
    #   Recommendation », « Supervised learning II », « Time series II », « Deep Learning II » ;
    #   ses COMPÉTENCES VISÉES nomment « computer vision », « détection d'anomalies »,
    #   « Business intelligence et les outils analytiques », « données non structurées »,
    #   « algèbre linéaire », semi-supervisé ; la page biomedicale.u-paris.fr ajoute en M2
    #   « Mise à niveau et Business Intelligence », « systèmes multimodaux », « IA responsable »,
    #   « pipelines de données ». ⛔ AUCUNE des trois ne nomme un OUTIL (ni Spark, ni Docker, ni
    #   un cloud) : les pages de cours ne donnent que titre et horaires. Les outils viennent donc
    #   de _CURRICULUM_FAMILLES, jamais d'une liste prêtée au programme.
    "programmation avancee", "apprentissage non supervise", "unsupervised learning",
    "apprentissage semi supervise", "semi supervised learning", "supervised learning",
    "mixture models", "factorisation", "recommendation", "systemes de recommandation",
    "series temporelles", "computer vision", "vision par ordinateur", "detection d anomalies",
    "anomaly detection", "business intelligence", "analyse et restitution", "droit informatique",
    "algebre lineaire", "donnees non structurees", "systemes multimodaux", "ia responsable",
    "data engineering", "pipelines de donnees", "embeddings", "generative ai",
    "ia pour l ecologie et la sante", "bioinformatique", "projet pluridisciplinaire",
}

# La preuve de famille apportée par le cursus, module -> famille.
_CURRICULUM_FAMILLES = {
    "big-data": {"big data analytics", "big data", "programmation distribuee"},
    "cloud": {"cloud computing"},
    "conteneurs": {"conteneurisation"},
    "mlops": {"packaging"},
    "ml": {"deep learning", "apprentissage supervise", "clustering", "reinforcement learning",
           "graph learning", "recommender systems", "reconnaissance des formes",
           "computer vision", "detection d anomalies", "mixture models", "time series"},
    # « le Business intelligence et les outils analytiques » (compétences visées) + le module M2
    # « Mise à niveau et Business Intelligence » : Power BI, Looker, Qlik, Metabase deviennent
    # crédibles quand une annonce les demande.
    "bi": {"business intelligence", "analyse et restitution"},
    "data-python": {"analyse et restitution", "statistique"},
    "llm": {"generative ia", "ia generative", "text mining", "nlp", "data embedding"},
    "web": {"programmation web"},
    "langages": {"python", "r"},
}


def _jamais_revendique() -> set[str]:
    """Ce qu'elle refuse de revendiquer, lu dans skills_never.txt. Vide par défaut.

    Le fichier est le RATTRAPAGE quand la règle de famille ment : Docker est attesté, donc
    Kubernetes passe la famille « conteneurs » — alors que ses notes l'enregistrent comme une
    lacune. Absent ou vide, rien n'est bloqué : c'est à elle de le remplir, rien n'y est écrit
    en son nom.
    """
    try:
        txt = (DOCUMENTS_DIR.parent / "skills_never.txt").read_text(encoding="utf-8")
    except Exception:
        return set()
    return {l.strip().lower() for l in txt.split("\n")
            if l.strip() and not l.lstrip().startswith("#")}

# Les familles d'outils. Une technologie n'est crédible sur son CV que si elle en a déjà une
# autre de la même famille : c'est ce qu'un recruteur vérifiera, et c'est ce qui rend le saut
# plausible plutôt que suspect.
_FAMILLES = {
    "langages": {"python", "java", "javascript", "typescript", "c++", "c#", "scala", "rust",
                 "golang", "php", "ruby", "perl", "matlab", "bash", "shell"},
    "ml": {"pytorch", "tensorflow", "keras", "jax", "scikit-learn", "sklearn", "xgboost",
           "lightgbm", "transformers", "huggingface"},
    "data-python": {"pandas", "numpy", "scipy", "matplotlib", "seaborn", "plotly", "polars",
                    "dask"},
    "bases": {"sql", "nosql", "postgres", "postgresql", "mysql", "oracle", "mongodb",
              "cassandra", "redis", "elasticsearch"},
    "big-data": {"spark", "pyspark", "hadoop", "hive", "kafka", "flink", "dask"},
    "orchestration": {"airflow", "dagster", "dbt", "prefect", "luigi"},
    "entrepots": {"snowflake", "databricks", "redshift", "bigquery", "synapse", "teradata"},
    "conteneurs": {"docker", "kubernetes", "k8s", "terraform", "ansible", "jenkins", "gitlab",
                   "github", "ci/cd", "git", "linux"},
    "cloud": {"aws", "gcp", "azure", "ec2", "s3", "sagemaker", "vertex"},
    "mlops": {"mlflow", "kubeflow", "wandb", "dvc", "bentoml", "ray"},
    "web": {"flask", "fastapi", "django", "spring", "node.js", "nodejs", "next.js", "nextjs",
            "react", "angular", "vue", "svelte"},
    # ⚠ PAS « sap » : dans une annonce c'est presque toujours l'ERP, pas un outil de BI, et
    #   l'ouvrir par un cours de Business Intelligence lui ferait revendiquer un progiciel qu'elle
    #   n'a jamais touché. Il reste dans _TECH_LEXICON, donc refusé faute de famille.
    "bi": {"powerbi", "power bi", "qlik", "looker", "superset", "metabase", "excel"},
    "llm": {"rag", "llm", "langchain", "llamaindex", "openai", "claude", "mistral", "bm25",
            "faiss", "pinecone", "weaviate", "chroma", "qdrant", "milvus"},
    "observabilite": {"grafana", "prometheus", "kibana"},
}


# Les outils qu'un recruteur data/IA reconnaît et vérifiera. Un terme d'ici absent de son
# dossier est une invention ; un mot français ordinaire n'y figure pas et passe sans bruit.
#
# ⚠ CERTAINS NOMS D'OUTILS SONT AUSSI DES MOTS FRANÇAIS COURANTS, et les garder ici coûte plus
#   cher que le risque qu'ils couvrent. Retirés après une vraie génération (2026-09-23) où
#   « tableau » a fait refuser un profil ET un groupe de puces parlant de TABLEAUX DE BORD —
#   c'est-à-dire précisément le vocabulaire Data Analyst qu'on cherche à reprendre. Même raison
#   pour « sas » (forme juridique omniprésente dans les annonces), « lambda » (« un utilisateur
#   lambda »), « julia » (un prénom), « go » (gigaoctet) et « r » (une lettre). C'est la même
#   famille de pièges que CLAUDE.md documente pour « agent de maîtrise » et « but ».
_TECH_LEXICON = {
    "python", "java", "javascript", "typescript", "scala", "rust", "golang", "c++", "c#",
    "php", "ruby", "perl", "matlab", "sql", "nosql", "bash", "shell",
    "pytorch", "tensorflow", "keras", "jax", "scikit-learn", "sklearn", "xgboost", "lightgbm",
    "pandas", "numpy", "scipy", "matplotlib", "seaborn", "plotly", "dask", "polars",
    "spark", "pyspark", "hadoop", "hive", "kafka", "flink", "airflow", "dagster", "dbt",
    "snowflake", "databricks", "redshift", "bigquery", "synapse", "teradata",
    "postgres", "postgresql", "mysql", "oracle", "mongodb", "cassandra", "redis", "elasticsearch",
    "docker", "kubernetes", "k8s", "terraform", "ansible", "jenkins", "gitlab", "github",
    "aws", "gcp", "azure", "ec2", "s3", "sagemaker", "vertex",
    "mlflow", "kubeflow", "wandb", "dvc", "bentoml", "ray",
    "flask", "fastapi", "django", "spring", "node.js", "nodejs", "next.js", "nextjs", "react",
    "angular", "vue", "svelte",
    "powerbi", "power bi", "qlik", "looker", "superset", "metabase", "sap", "excel",
    "rag", "llm", "langchain", "llamaindex", "huggingface", "transformers", "openai", "claude",
    "mistral", "bm25", "faiss", "pinecone", "weaviate", "chroma", "qdrant", "milvus",
    "nlp", "mlops", "devops", "ci/cd", "git", "linux", "grafana", "prometheus", "kibana",
}

# about_me.txt NOMME certains de ces outils — pour INTERDIRE de les revendiquer (« pas de
# Kubernetes, pas de Terraform, pas de Databricks, pas de Django »). Les chercher dans le
# fichier les faisait entrer dans le vocabulaire AUTORISÉ, exactement à l'envers de la consigne.
def allowed_vocabulary(tex: str) -> set[str]:
    """Tout ce qu'elle peut dire d'elle-même : le CV lui-même plus son dossier."""
    # LE TRAIT D'UNION ET LA BARRE FONT PARTIE DU MOT. Sans eux, « Scikit-learn » — qui est
    # écrit noir sur blanc dans son bloc de compétences — se coupait en « scikit » et « learn »,
    # et la recherche de « scikit-learn » échouait : le garde refusait un profil citant une
    # compétence qu'elle a vraiment. Même effet sur fine-tuning, ci/cd, node.js, next.js.
    # Elle l'a vu avant moi (2026-09-23).
    mot = r"[A-Za-zÀ-ÿ0-9+#./-]+"
    words = set(re.findall(mot, strip_latex(tex).lower()))
    try:
        words |= set(re.findall(mot,
                                (DOCUMENTS_DIR.parent / "about_me.txt").read_text(encoding="utf-8").lower()))
    except Exception:
        pass
    # CE QU'ELLE SAIT ET QU'ELLE N'A ÉCRIT NULLE PART (2026-10-06, sa demande : « il y a des
    # choses que je sais, j'oublie juste de les mentionner »). Le vocabulaire venait du CV plus
    # about_me.txt, donc une compétence réelle mais jamais notée était refusée faute de preuve,
    # et la candidature partait en la taisant. skills_extra.txt est le canal où ELLE atteste,
    # une fois, et c'est réutilisé par tous les CV et toutes les lettres.
    # ⚠ Ce n'est PAS un assouplissement : ce qu'elle refuse (skills_never.txt) est retiré en dernier,
    #   donc les technologies qu'elle ne connaît pas restent bloquées même écrites ici.
    try:
        extra = (DOCUMENTS_DIR.parent / "skills_extra.txt").read_text(encoding="utf-8")
        words |= set(re.findall(mot, "\n".join(
            l for l in extra.split("\n") if l.strip() and not l.lstrip().startswith("#")).lower()))
    except Exception:
        pass
    # …et les morceaux séparément, pour que « Scikit-learn » autorise aussi « scikit ».
    words |= {p for w in list(words) for p in re.split(r"[-/]", w) if p}
    # Les modules du master, repris de la fiche officielle : elle les traite comme acquis.
    words |= {p for m in _CURRICULUM for p in m.split()}
    return words - _jamais_revendique()


def invented_terms(text: str, vocab: set[str]) -> list[str]:
    """Les TECHNOLOGIES du texte proposé qui ne sont nulle part dans son dossier.

    La première version testait la FORME du mot — majuscule, chiffre, ponctuation de code — et
    exigeait que tout terme « technique » figure dans son dossier. Rien ne distingue
    structurellement « Databricks » de « Chez », et son dossier est en anglais : le premier
    profil réellement proposé a été refusé pour le mot « Chez ». Un refus garde le paragraphe
    d'origine, donc c'était sûr, mais ça rendait la personnalisation inutilisable.

    C'est donc un LEXIQUE d'outils, pas une heuristique : un mot français ordinaire n'y est pas
    et passe, une technologie qu'elle n'a jamais utilisée y est et bloque. Le risque résiduel
    est un outil obscur absent du lexique ; le prompt l'interdit par ailleurs, et ce sont les
    outils COURANTS qu'un recruteur vérifiera en entretien.
    """
    out = []
    # La ponctuation devient de l'espace AVANT la recherche : « Power BI, partagé » ne se
    # terminait pas par un espace, donc la recherche de « power bi » entourée d'espaces
    # échouait et laissait passer précisément l'outil qu'elle n'a jamais ouvert.
    low_all = " " + re.sub(r"[^a-z0-9à-ÿ+#./-]+", " ", (text or "").lower()).strip() + " "
    # « Power BI » est DEUX tokens : un découpage en mots ne peut pas le voir, et c'est
    # précisément l'outil que l'annonce Air France demandait et qu'elle n'a jamais utilisé.
    for phrase in (t for t in (_jamais_revendique() | _TECH_LEXICON) if " " in t):
        if f" {phrase} " in low_all and phrase not in vocab:
            out.append(phrase)
    for m in re.finditer(r"[A-Za-zÀ-ÿ][A-Za-z0-9+#./-]*", text or ""):
        tok = m.group(0)
        low = tok.lower().strip(".")
        if low in _jamais_revendique():
            out.append(tok)
        elif low in _TECH_LEXICON and low not in vocab:
            out.append(tok)
    return sorted(set(out))

# La police d'en-tête n'a pas de glyphe pour les séparateurs typographiques : un « · » proposé
# par le plan est sorti en « ů » sur le premier CV produit, en tête de page. Le dépôt documente
# déjà le piège (« un tiret cadratin est silencieusement supprimé — sépare avec
# {\color{gold}$\cdot$} »), mais rien ne l'appliquait à un en-tête venu du modèle.
_HEAD_SEP = re.compile(r"\s*[·•|–—/]+\s*")


# ⚠ UN « & » NU DANS UN TITRE TUE LA COMPILATION, et c'est le caractère le plus probable qu'un
# titre taillé contienne : « R&D IA », « Recherche & Développement », « Data & IA ». tectonic
# répond « Misplaced alignment tab character & » et le CV n'existe pas. Jusqu'au 2026-10-06 la
# règle était « écrivez \& » — c'est-à-dire une consigne, à un appelant qui peut être un MODÈLE.
# Elle est donc appliquée en code.
# ⚠ ON N'ÉCHAPPE PAS TOUT : ces champs acceptent du LaTeX légitime, et la convention du dépôt
#   veut `{\color{gold}$\cdot$}` comme séparateur. Donc `$`, `\` et les accolades restent
#   intacts ; seuls les caractères qui n'ont AUCUN usage valable ici sont neutralisés, et
#   seulement s'ils ne sont pas déjà échappés.
_NU = re.compile(r"(?<!\\)([&%#])")


def escape_header_field(txt: str) -> str:
    """Neutralise les caractères qui font échouer la compilation, sans toucher au LaTeX voulu."""
    return _NU.sub(r"\\\1", txt or "")


# SON TITRE EST AU FÉMININ (2026-11-10). Un en-tête tiré d'une annonce (« Développeur (H/F) ») ou
# écrit par le modèle (« INGÉNIEUR IA RAG ET AGENTS ») arrivait au masculin sur le CV d'une femme.
# Une forme inclusive déjà écrite (« Développeur·se », « Ingénieur/e ») n'est pas touchée.
_FEMININ = [(r"ing[ée]nieur", "e"), (r"d[ée]veloppeur", "→se"), (r"consultant", "e"),
            (r"charg[ée]", "e"), (r"analyste", ""), (r"architecte", "")]


def au_feminin(titre: str) -> str:
    def un(m: re.Match) -> str:
        mot, fin = m.group(0), next(f for p, f in _FEMININ if re.fullmatch(p, m.group(0), re.I))
        if not fin:
            return mot
        if fin == "→se":                      # développeur -> développeuse
            base, ajout = mot[:-1], "se"
            return base + (ajout.upper() if mot.isupper() else ajout)
        return mot + (fin.upper() if mot.isupper() else fin)
    motif = r"(?<![\w])(?:" + "|".join(p for p, _ in _FEMININ) + r")(?![\wéÉ·/(.\-])"
    return re.sub(motif, un, titre or "", flags=re.I)


def clean_headline(h: str) -> str:
    """Un en-tête sûr à injecter tel quel dans le LaTeX."""
    h = _HEAD_SEP.sub(r" {\\color{gold}$\\cdot$} ", (h or "").strip())
    h = h.replace("&", r"\&") if r"\&" not in h else h
    h = sans_cadratin(h)
    h = re.sub(r"[^\w\s\\{}$&+#.'-]", "", h, flags=re.UNICODE)
    return re.sub(r"\s{2,}", " ", h).strip()


# ⚠ AUCUN TIRET CADRATIN DANS UN TEXTE ÉCRIT PAR LE MODÈLE (2026-10-07, sa consigne : « ne
#   mets jamais ce signe dans un CV ou une lettre, ça se voit que c'est généré par une IA »).
#   Le caractère ne se tape pas au clavier français : sa seule présence signe la machine. Il est
#   RETIRÉ plutôt que de faire refuser la phrase — refuser garderait le texte d'origine et
#   perdrait une personnalisation correcte pour un signe de ponctuation.
_CADRATIN = re.compile(r"\s*[—–]\s*")


def sans_cadratin(txt: str) -> str:
    """Remplace tout tiret cadratin par une virgule, en évitant « ,, » et « , . »."""
    out = _CADRATIN.sub(", ", txt or "")
    out = re.sub(r",\s*,", ",", out)
    return re.sub(r",\s*([.;:!?])", r"\1", out)


def apply_profil(tex: str, profil: str) -> tuple[str, str]:
    """Remplace le paragraphe de profil. Renvoie (tex, motif de refus ou '')."""
    m = _PROFIL_RE.search(tex)
    if not m:
        return tex, "aucun repère @profil dans le modèle LaTeX"
    txt = sans_cadratin(profil or "").strip()
    if not (60 <= len(txt) <= 700):
        return tex, f"longueur inattendue ({len(txt)} caractères)"
    bad = invented_terms(strip_latex(txt), allowed_vocabulary(tex))
    if bad:
        return tex, "termes absents de son dossier : " + ", ".join(bad[:6])
    return tex[:m.start("body")] + txt + tex[m.end("body"):], ""


_BULLETS_RE = re.compile(r"% @bullets id=(?P<id>[\w-]+)\n(?P<body>.*?)\n% @endbullets", re.S)
_ITEM_RE = re.compile(r"\\cvItem\{", re.S)
_NUM_RE = re.compile(r"\d[\d\s.,/%-]*")


def bullet_groups(tex: str) -> dict[str, list[str]]:
    """Les puces actuelles, par groupe. C'est ce qu'on donne au modèle à réécrire."""
    out = {}
    for m in _BULLETS_RE.finditer(tex):
        out[m.group("id")] = _split_items(m.group("body"))
    return out


def _split_items(body: str) -> list[str]:
    r"""Le contenu de chaque \cvItem{...}, accolades équilibrées."""
    items, i = [], 0
    while True:
        m = _ITEM_RE.search(body, i)
        if not m:
            return items
        depth, j = 1, m.end()
        while j < len(body) and depth:
            depth += (body[j] == "{") - (body[j] == "}")
            j += 1
        items.append(body[m.end():j - 1])
        i = j


def _numbers(text: str) -> set[str]:
    return {re.sub(r"[\s.,]", "", n) for n in _NUM_RE.findall(text or "") if re.sub(r"\D", "", n)}


def apply_bullets(tex: str, proposals: dict, vocab: set[str] | None = None) -> tuple[str, list[str]]:
    """Réécrit les puces, groupe par groupe. Renvoie (tex, journal des refus).

    ⚠ DEUX GARDES, ET LE SECOND EST LE PLUS IMPORTANT.
      · Aucune technologie absente de son dossier (même lexique que le profil).
      · AUCUN CHIFFRE QUI N'EST PAS DÉJÀ DANS LA PUCE D'ORIGINE. La méthode XYZ — « j'ai
        accompli X, mesuré par Y, en faisant Z » — pousse à quantifier, et quantifier pousse
        à inventer : « réduit de 40 % », « sur 3 To de données ». Un chiffre faux sur un CV
        est vérifiable en entretien et coûte la candidature. Les chiffres se REPRENNENT, ils
        ne se produisent pas.
      · Jamais PLUS de puces qu'à l'origine, et pas plus de 15 % de texte en plus : la page
        est déjà juste, et l'ajustement automatique paierait la différence en sacrifiant un
        projet.
    Un groupe qui échoue garde ses puces d'origine — les autres passent quand même.
    """
    vocab = vocab if vocab is not None else allowed_vocabulary(tex)
    journal = []
    for gid, items in (proposals or {}).items():
        m = next((x for x in _BULLETS_RE.finditer(tex) if x.group("id") == gid), None)
        if not m:
            journal.append(f"{gid} : groupe inconnu")
            continue
        avant = _split_items(m.group("body"))
        # UNE CHAÎNE EST UNE PUCE, PAS UNE LISTE DE CARACTÈRES. Le modèle rend parfois
        # "bullets": {"outreach-agent": "texte"} au lieu d'une liste d'un élément ; itérer
        # dessus donnait 284 puces et le groupe était refusé — une réponse valide jetée pour
        # sa forme. Vu le 2026-09-24 en construisant le CV fullstack.
        if isinstance(items, str):
            items = [items]
        # Le tiret cadratin est RETIRÉ, pas refusé : refuser garderait la puce d'origine et
        # perdrait une personnalisation correcte pour un signe de ponctuation.
        items = [sans_cadratin(str(x)).strip() for x in (items or []) if str(x).strip()]
        if not items or len(items) > len(avant):
            journal.append(f"{gid} : {len(items)} puce(s) pour {len(avant)} — refusé")
            continue
        plats = [strip_latex(x) for x in items]
        bad = sorted({t for x in plats for t in invented_terms(x, vocab)})
        if bad:
            journal.append(f"{gid} : outils absents de son dossier — {', '.join(bad[:4])}")
            continue
        # ⚠ L'ORIGINAL SE LIT AUSSI SANS LaTeX (2026-11-02). Brut, « 3\,380 » donne « 3 » et
        #   « 380 » ; la proposition, elle, est comparée une fois nettoyée, donc « 3380 ». Toute
        #   réécriture de la puce de l'agent qui REPRENAIT ses chiffres tels quels était refusée
        #   pour « chiffres inventés ». Même piège que _attested_numbers dans letter_lint.
        connus = (_numbers(" ".join(avant)) | _numbers(" ".join(strip_latex(x) for x in avant))
                  | _numbers(" ".join(
                      (DOCUMENTS_DIR.parent / "about_me.txt").read_text(encoding="utf-8")
                      if (DOCUMENTS_DIR.parent / "about_me.txt").exists() else "")))
        inventes = sorted(_numbers(" ".join(plats)) - connus)
        if inventes:
            journal.append(f"{gid} : chiffres inventés — {', '.join(inventes[:4])}")
            continue
        if len(" ".join(plats)) > len(" ".join(strip_latex(x) for x in avant)) * 1.30 + 40:
            journal.append(f"{gid} : trop long, la page ne tiendrait pas")
            continue
        corps = "\n".join("      \\cvItem{" + x + "}" for x in items)
        tex = tex[:m.start("body")] + "    \\cvBullets{\n" + corps + "\n    }" + tex[m.end("body"):]
    return tex, journal


# ══ LES COMPÉTENCES QUE L'ANNONCE DEMANDE ET QU'ON N'EST PAS SÛR QU'ELLE AIT ════════════════
# Sa décision du 2026-10-06, confirmée deux fois : « quand une compétence est dans l'offre, que
# tu n'es pas sûr que je la connaisse mais qu'elle est proche de mon domaine, mets-la dans mes
# compétences si ça sert ma candidature ».
#
# IL Y A TROIS CAS, PAS DEUX, et c'est ce qui rend cette ouverture tenable :
#   · attesté  — dans le CV, dans about_me.txt ou dans skills_extra.txt → déjà autorisé ;
#   · INCERTAIN — reconnu comme une technologie de son domaine, demandé par l'annonce, absent de
#     son dossier → c'est CE cas qu'elle ouvre ici ;
#   · refusé par elle — skills_never.txt, le fichier qu'ELLE remplit, pour les cas où la
#     règle de famille ment (Docker attesté fait passer Kubernetes, qui est une lacune).
#
# ⚠ TOUT AJOUT EST ANNONCÉ, NOMMÉMENT. Un mot-clé posé sur son CV sans preuve est un mot-clé
#   qu'un entretien technique lui demandera de défendre ; elle doit donc savoir lequel a été
#   ajouté, pour le préparer ou le retirer. Un ajout silencieux serait le vrai danger.
_MAX_SKILLS_AJOUTEES = 4


# ⚠ `.title()` NE SAIT PAS ÉCRIRE UN NOM D'OUTIL : il rend « Fastapi », « Postgresql »,
#   « Ci/Cd ». Sur un CV ça fait négligé, et c'est exactement le genre de détail qu'un lecteur
#   technique remarque avant tout le reste. Les formes non évidentes sont donc écrites.
_AFFICHAGE = {
    "fastapi": "FastAPI", "postgresql": "PostgreSQL", "postgres": "PostgreSQL", "jax": "JAX",
    "mysql": "MySQL", "mongodb": "MongoDB", "nosql": "NoSQL", "sql": "SQL",
    "ci/cd": "CI/CD", "node.js": "Node.js", "nodejs": "Node.js", "next.js": "Next.js",
    "nextjs": "Next.js", "scikit-learn": "Scikit-learn", "tensorflow": "TensorFlow",
    "pytorch": "PyTorch", "bigquery": "BigQuery", "powerbi": "Power BI", "power bi": "Power BI",
    "mlops": "MLOps", "devops": "DevOps", "nlp": "NLP", "llm": "LLM", "rag": "RAG",
    "aws": "AWS", "gcp": "GCP", "ec2": "EC2", "s3": "S3", "k8s": "K8s", "dbt": "dbt",
    "huggingface": "Hugging Face", "openai": "OpenAI", "llamaindex": "LlamaIndex",
    "langchain": "LangChain", "mlflow": "MLflow", "kubeflow": "Kubeflow", "bentoml": "BentoML",
    "xgboost": "XGBoost", "lightgbm": "LightGBM", "numpy": "NumPy", "scipy": "SciPy",
    "matplotlib": "Matplotlib", "bm25": "BM25", "faiss": "FAISS", "c++": "C++", "c#": "C#",
    "javascript": "JavaScript", "typescript": "TypeScript", "golang": "Go",
}


# ⚠ UN MÊME OUTIL S'ÉCRIT DE PLUSIEURS FAÇONS, et la comparaison brute ne le voit pas : le CV
#   dit « Node.js » et « Scikit-learn », et l'annonce écrit « NodeJS » et « sklearn » — les deux
#   étaient ajoutés comme s'ils étaient nouveaux, donc le bloc Compétences affichait les deux
#   formes du même outil côte à côte. On compare des formes canoniques.
_ALIAS = {
    "nodejs": "node.js", "node.js": "node.js", "nextjs": "next.js", "next.js": "next.js",
    "sklearn": "scikit-learn", "scikit-learn": "scikit-learn", "k8s": "kubernetes",
    "kubernetes": "kubernetes", "powerbi": "power bi", "power bi": "power bi",
    "postgres": "postgresql", "postgresql": "postgresql", "golang": "go", "pyspark": "spark",
    "huggingface": "hugging face", "tf": "tensorflow", "js": "javascript",
}


def _canon(t: str) -> str:
    t = (t or "").lower().strip()
    return _ALIAS.get(t, t.replace(".", ""))


def _affichage(t: str) -> str:
    return _AFFICHAGE.get(t, t.title())


def offer_skills_to_add(tex: str, offer_text: str, company: str = "") -> list[str]:
    """Les technologies que l'annonce nomme, absentes du CV, et qu'on peut légitimement ajouter."""
    if not offer_text:
        return []
    # ⚠ LE POINT FINAL D'UNE PHRASE SE COLLE AU MOT. Le motif doit contenir « . » pour lire
    #   « node.js », « next.js » et « scikit-learn » — mais « Keras. » en fin de phrase sort
    #   alors comme « keras. » et ne correspond à rien. Un outil cité en dernier était donc
    #   invisible, sans que rien ne le signale. On garde les deux formes.
    def _jetons(txt: str) -> set[str]:
        bruts = re.findall(r"[a-z0-9+#./-]+", txt.lower())
        return set(bruts) | {b.strip("./-") for b in bruts}

    deja = _jetons(strip_latex(tex))
    # ⚠ UNE TECHNOLOGIE NIÉE N'EST PAS UNE TECHNOLOGIE DEMANDÉE. « Nous ne faisons pas de
    #   Spark », « architecture sans Kafka », « ni Hadoop ni Hive » : la lire comme une exigence
    #   met sur son CV exactement ce que l'employeur dit NE PAS vouloir. Même famille de piège
    #   que le télétravail nié dans descriptions.py, où « pas de télétravail » ressortait comme
    #   une OFFRE de télétravail. On neutralise la fenêtre qui suit une marque de négation.
    texte = re.sub(r"(?i)\b(?:pas d[eu']?|sans|ni|aucun[e]?|non|no|without|not)\b[^.;!?\n]{0,60}",
                   " ", offer_text)
    dit = _jetons(texte)
    # ⚠ LES NOMS EN DEUX MOTS ÉTAIENT INVISIBLES (2026-10-16) : le texte est découpé en mots
    #   isolés, donc « power bi » ne pouvait JAMAIS correspondre — Power BI, l'outil le plus
    #   demandé des annonces Data Analyst, n'était jamais proposé. On les cherche en entier.
    dit |= {t for t in _TECH_LEXICON
            if " " in t and re.search(rf"(?<![a-z]){re.escape(t)}(?![a-z])", texte.lower())}
    # Les familles dans lesquelles elle a une preuve : c'est ce qui rend un ajout crédible.
    siennes = {f for f, membres in _FAMILLES.items() if membres & deja}
    # LE CURSUS COMPTE COMME PREUVE (sa décision du 2026-10-06) : « Big Data Analytics » au
    # programme rend Spark crédible, là où rien dans son CV ne le faisait.
    # ⚠ DÉDUIT DES MODULES, PAS DES CLÉS. Ouvrir une famille sur la seule présence de sa clé
    #   fait mentir la structure : retirer « Big Data Analytics » de _CURRICULUM laisserait la
    #   famille big-data ouverte, donc Spark crédible, sans qu'aucun module ne le justifie.
    siennes |= {f for f, modules in _CURRICULUM_FAMILLES.items() if modules & _CURRICULUM}
    refuses = _jamais_revendique()
    employeur = set(re.findall(r"[a-z0-9+#./-]+", (company or "").lower()))
    out = []
    # La forme CANONIQUE gagne : entre « Spark » et « PySpark », l'ordre alphabétique retenait
    # PySpark, qui est le nom de la liaison Python, pas celui de l'outil qu'un recruteur cherche.
    # ⚠ LE PLAFOND TRANCHE PAR ORDRE D'APPARITION DANS L'ANNONCE (2026-10-16), pas par ordre
    #   alphabétique : maintenant que tout son domaine peut entrer, une annonce en nomme souvent
    #   plus que le plafond, et ce qu'elle cite en premier est d'ordinaire l'exigence centrale.
    #   L'alphabet aurait gardé « airflow » et sacrifié « spark » sur une annonce Spark.
    bas = texte.lower()

    def _rang(x: str) -> int:
        m = re.search(rf"(?<![a-z0-9]){re.escape(x)}(?![a-z0-9])", bas)
        return m.start() if m else len(bas)

    for t in sorted(_TECH_LEXICON & dit, key=lambda x: (x != _canon(x), _rang(x), x)):
        if t in deja or _canon(t) in {_canon(d) for d in deja if d in _TECH_LEXICON}:
            continue
        if t in refuses:
            continue
        # ⚠ LE NOM DE L'EMPLOYEUR N'EST PAS UNE COMPÉTENCE (2026-11-16). « Mistral » est aussi une
        #   famille de modèles, donc une annonce de Mistral AI le faisait entrer dans « Also » —
        #   le CV envoyé à Mistral listait « Mistral » comme un outil qu'elle maîtrise.
        if t in employeur:
            continue
        famille = next((f for f, membres in _FAMILLES.items() if t in membres), None)
        # SON DOMAINE SUFFIT (sa décision du 2026-10-16) : « in jobs similar staff put them on the
        # cv, even if they are not explicitly stated in my profile ». Jusque-là une famille sans
        # preuve restait fermée, donc Airflow, Snowflake, Databricks ou Grafana n'entraient
        # JAMAIS, même demandés en toutes lettres par l'annonce. Désormais tout outil d'une
        # famille data / IA / dev de _FAMILLES entre ; `siennes` ne sert plus qu'à l'ORDRE (ce qui
        # est prouvé passe d'abord quand le plafond tranche).
        # ⚠ Ce qui reste refusé : un outil hors de ces familles (SAP, un ERP, un logiciel métier
        #   qui n'a rien à voir avec son domaine) et tout ce qu'elle écrit dans skills_never.txt.
        if famille is None:
            continue
        # Une même techno sous deux noms (node.js/nodejs) ne compte qu'une fois.
        if any(_canon(t) == _canon(o) for o in out):
            continue
        out.append(t)
    return out[:_MAX_SKILLS_AJOUTEES]


def add_offer_skills(tex: str, termes: list[str], lang: str = "fr") -> str:
    """Ajoute ces termes en fin de bloc Compétences, sur leur propre étiquette."""
    m = _SKILLS_RE.search(tex)
    if not m or not termes:
        return tex
    # ⚠ « C# » TUAIT LA COMPILATION (2026-11-02) : un « # » nu arrête tectonic, et l'ancienne
    #   page recopiait alors en silence le CV de la construction précédente — Artelia a reçu
    #   celui de Studi. Même neutralisation que l'en-tête.
    jolis = ", ".join(r"\textbf{%s}" % escape_header_field(_affichage(t)) for t in termes)
    # ⚠ AJOUTÉ EN FIN DE LIGNE EXISTANTE, PAS SUR UNE LIGNE NOUVELLE. Une ligne de plus dans le
    # bloc Compétences a coûté un PROJET entier au premier essai : la page est fixe, et
    # l'auto-fit paie toujours avec un bloc. Collé au bout de la dernière ligne, l'ajout ne
    # coûte au pire qu'un retour à la ligne.
    lignes = [l for l in m.group("body").rstrip("\n").split("\\\\\n") if l.strip()]
    # ⚠ SUR LA LIGNE LA PLUS COURTE, pas sur la dernière. Collé en bout de la ligne la plus
    # longue, l'ajout la fait déborder d'un retour à la ligne — mesuré : 5pt de trop, et
    # l'auto-fit paie 5 points avec un PROJET entier. La ligne la plus courte a la place.
    i = min(range(len(lignes)), key=lambda k: len(strip_latex(lignes[k])))
    # ⚠ L'ÉTIQUETTE SUIT LA LANGUE DU CV. Codée en dur en français, elle écrivait
    #   « Également » au milieu du CV anglais — une faute visible dès la première ligne du bloc
    #   Compétences, sur le document qui part aux employeurs internationaux.
    mot = "Également" if lang == "fr" else "Also"
    lignes[i] = (lignes[i].rstrip() + r" $\cdot$ {\color{mutedText}" + mot + "} " + jolis)
    return tex[:m.start("body")] + "\\\\\n".join(lignes) + "\n" + tex[m.end("body"):]


def apply_skill_order(tex: str, order: list[str]) -> tuple[str, list[str]]:
    """Remonte les lignes de compétences nommées, dans l'ordre donné. Le CONTENU ne bouge pas."""
    m = _SKILLS_RE.search(tex)
    if not m or not order:
        return tex, []
    rows = [r for r in m.group("body").split("\\\\\n") if r.strip()]
    def rank(row):
        lab = strip_latex(row).lower()
        for i, want in enumerate(order):
            if want and want.strip().lower()[:10] in lab[:60]:
                return i
        return len(order) + rows.index(row)
    scored = sorted(rows, key=rank)
    if scored == rows:
        return tex, []
    return (tex[:m.start()] + "% @skills\n" + "\\\\\n".join(scored) + "\n% @endskills\n"
            + tex[m.end():]), strip_latex(scored[0]).split()[:2]


def plan_drop_order(tex: str, sacrifice: list[str], focus: str,
                    keywords: set[str] | None = None) -> list[dict]:
    """L'ordre de sacrifice voulu par le modèle, complété par l'ordre déterministe.

    Un identifiant inconnu est ignoré et un bloc `keep` reste intouchable : un plan mal formé
    ne peut donc que réordonner, jamais faire disparaître le flagship ni inventer un bloc. Ce
    qu'il ne cite pas garde l'ordre calculé par le code, donc la liste reste complète même si
    le modèle n'en nomme qu'un.
    """
    fallback = drop_order(tex, focus, keywords)
    by_id = {b["id"]: b for b in fallback}
    out = [by_id[i] for i in (sacrifice or []) if i in by_id]
    out += [b for b in fallback if b not in out]
    return out


def strip_block(tex: str, block_id: str) -> str:
    """Remove one @cvblock by id, leaving a comment in its place so the CV stays auditable."""
    for m in _CVBLOCK_RE.finditer(tex):
        attrs = dict(kv.split("=", 1) for kv in m.group("attrs").split() if "=" in kv)
        if attrs.get("id") == block_id:
            return (tex[:m.start()]
                    + f"% [cv_builder] '{block_id}' omitted from this build to fit one page\n"
                    + tex[m.end():])
    return tex


def tex_overflow(tectonic_output: str) -> float | None:
    """Points by which the CV's content runs past the space available. None if not reported.

    The main column is a `minipage[t][\\paperheight]` — a fixed-height box that can neither grow
    nor break. LaTeX does not error on overfull content there: it draws the excess BELOW the page
    edge, invisible in every viewer and in print. That is how the Recherche section (her published
    Hugging Face article) came to be missing from every CV attached to a follow-up, while the
    build printed success.

    The .tex boxes the column and reports `CVFIT content=<h>pt available=<a>pt`. We read that
    instead of measuring the PDF because `pdftotext` DROPS text drawn far enough below the page
    edge: it under-reported this very overflow as 18pt against a true 77pt, and its estimate was
    not monotonic in the spacing factor, so an auto-fit built on it would happily converge on a
    CV that still truncates.
    """
    m = None
    for m in re.finditer(r"CVFIT content=([0-9.]+)pt available=([0-9.]+)pt", tectonic_output):
        pass          # keep the LAST report — tectonic typesets more than one pass
    if m is None:
        return None
    return float(m.group(1)) - float(m.group(2))


# ---------------------------------------------------------------------------
# Role-focus profiles
# ---------------------------------------------------------------------------

FOCUS_FR = {
    "ai": {
        "headline": r"IA \& MLOPS ENGINEER",
        "subtitle": r"Ingénieure IA \& Données",
        "search": "une \\textbf{alternance M1} en \\textbf{Ingénierie IA \\& MLOps}",
    },
    "backend": {
        "headline": r"BACKEND \& SOFTWARE ENGINEER",
        "subtitle": r"Génie Logiciel \& IA",
        "search": "une \\textbf{alternance M1} en \\textbf{Développement Backend \\& IA}",
    },
    "mlops": {
        # "DevOps" earns its place here rather than being a keyword stuffed in: French alternance
        # postings in this family are titled "DevOps / MLOps" far more often than "MLOps" alone —
        # GE HealthCare's Buc opening is literally "Alternant·e DevOps / MLOps" — and an ATS
        # screens on the words in the title. It is also accurate: Docker, CI/CD, Git and Linux are
        # already on the skills line. Kubernetes is deliberately NOT added; that is a real gap.
        "headline": r"DEVOPS \& MLOPS ENGINEER",
        "subtitle": r"DevOps, MLOps \& Infrastructure IA",
        "search": "une \\textbf{alternance M1} en \\textbf{MLOps \\& Ingénierie de Plateformes IA}",
    },
    "data": {
        "headline": r"DATA ENGINEER \& IA",
        "subtitle": r"Ingénierie des Données \& IA",
        "search": "une \\textbf{alternance M1} en \\textbf{Data Engineering \\& IA}",
    },
    "fullstack": {
        "headline": r"FULLSTACK \& IA",
        "subtitle": r"Développement Fullstack \& IA",
        "search": "une \\textbf{alternance M1} en \\textbf{Développement Fullstack \\& IA}",
    },
}

# ---------------------------------------------------------------------------
# Alternance rhythm — ALWAYS on the CV
# ---------------------------------------------------------------------------
# Zineb's standing instruction, 2026-09-19: "please indicate the votre rythme
# d'alternance (which is three days at university, two at company), always do in the cv".
# Postings ask for it outright — Crédit Agricole CIB réf. 2026-110677 says "indiquez dans le
# titre de votre CV votre rythme d'alternance et votre formation" — and a recruiter who cannot
# see the rhythm cannot check it against the team's own needs, so the application stalls on a
# question that never had to be asked. Appended to the FINAL subtitle, after any --subtitle
# override, so neither a focus preset nor a per-employer override can silently drop it.
# The base .tex header offers all three contract types at once. On an ALTERNANCE application that
# reads as shopping around, and CLAUDE.md's contract-ask rule already says never to list all three —
# the agent leads with whatever fits the posting. Stripped for --contract alternance (the default),
# which also buys back a line of header and, at 1pt over, a whole project block.
# Zineb's call, 2026-09-19.
CONTRACT_MENU_FR = r"$\cdot$ CDI, CDD ou alternance"
CONTRACT_MENU_EN = r"$\cdot$ Permanent, fixed-term or apprenticeship"

# ⚠ THE SECOND HALF OF THE RHYTHM IS A SELLING POINT, AND IT WAS MISSING (2026-09-20). The
# official fiche de formation (`Fiche_Formation_M12 MLSD_20260116.pdf`) states the M1 rhythm as
# "3 jours en formation / 2 jours en entreprise JUSQU'À MARS", then "TEMPS COMPLET EN ENTREPRISE
# À PARTIR D'AVRIL". The CV only ever said the 3j/2j part, which understates what the employer
# actually gets: a full-time engineer for the back half of the year. Recruiters weigh exactly
# that when they compare an alternant against an intern.
# ⚠ QUEL MASTER, ET POUR COMBIEN DE TEMPS — les deux faits qui décident du CONTRAT, et ils
# étaient en bas de page (2026-10-05, après avoir repensé l'ordre des sections avec elle).
# Un recruteur d'alternance lit en deux temps : un FILTRE (éligible ? bon niveau ? bon rythme ?
# bonnes dates ?), puis une COMPARAISON avec les autres candidatures. Les faits du filtre
# doivent être dans le tiers haut, sans quoi il rejette avant d'arriver à ce qui la distingue.
# L'en-tête portait déjà le rythme, la disponibilité, le lieu et le permis — mais ni le diplôme
# préparé ni la durée, c'est-à-dire précisément ce que l'employeur doit savoir pour signer.
# Même mécanique que RHYTHM_FR : ajouté au sous-titre FINAL, donc ni un préréglage de focus ni
# une surcharge par employeur ne peut le laisser tomber en silence. Le reste de la formation
# (Avignon, ENSIA, le bac) garde sa place en bas : c'est de la comparaison, pas du filtre.
PROGRAMME_FR = r"\textbf{M1-M2 MLSD}, Université Paris Cité $\cdot$ \textbf{alternance 24 mois recherchée}"
PROGRAMME_EN = r"\textbf{M.Sc. MLSD}, Université Paris Cité $\cdot$ \textbf{seeking a 24-month apprenticeship}"

# UN CV DE STAGE NE PARLE PAS D'ALTERNANCE (2026-11-06). Depuis qu'elle postule aussi à des stages,
# l'en-tête annonçait « alternance 24 mois · 3j université / 2j entreprise » sur une candidature
# de stage à temps plein — le premier fait que lit le recruteur, et il est hors sujet.
PROGRAMME_STAGE_FR = (r"\textbf{M1-M2 MLSD}, Université Paris Cité $\cdot$ "
                      r"\textbf{stage de 4 à 6 mois dès le 15 avril}")
PROGRAMME_STAGE_EN = (r"\textbf{M.Sc. MLSD}, Université Paris Cité $\cdot$ "
                      r"\textbf{4-6 month internship from 15 April}")
RHYTHM_FR = r"3j université / 2j entreprise, puis temps plein en entreprise dès avril"
RHYTHM_EN = r"3 days university / 2 days on site, then full-time on site from April"

FOCUS_EN = {
    "ai": {
        "headline": r"AI \& MLOPS ENGINEER",
        "subtitle": r"AI Engineering \& MLOps",
        "search": "an \\textbf{M1 Apprenticeship} in \\textbf{AI \\& MLOps Engineering}",
    },
    "backend": {
        "headline": r"BACKEND \& SOFTWARE ENGINEER",
        "subtitle": r"Software Engineering \& AI",
        "search": "an \\textbf{M1 Apprenticeship} in \\textbf{Backend \\& AI Engineering}",
    },
    "mlops": {
        "headline": r"DEVOPS \& MLOPS ENGINEER",
        "subtitle": r"DevOps, MLOps \& AI Platform Engineering",
        "search": "an \\textbf{M1 Apprenticeship} in \\textbf{MLOps \\& AI Platform Engineering}",
    },
    "data": {
        "headline": r"DATA ENGINEER \& AI",
        "subtitle": r"Data Engineering \& AI",
        "search": "an \\textbf{M1 Apprenticeship} in \\textbf{Data Engineering \\& AI}",
    },
    "fullstack": {
        "headline": r"FULLSTACK \& AI ENGINEER",
        "subtitle": r"Fullstack Development \& AI",
        "search": "an \\textbf{M1 Apprenticeship} in \\textbf{Fullstack \\& AI Development}",
    },
}


def _detect_focus(role: str) -> str:
    """Infer focus from a role title string."""
    r = (role or "").lower()
    if any(k in r for k in ["mlops", "platform", "sre", "devops", "infra"]):
        return "mlops"
    if any(k in r for k in ["data engineer", "data analyst", "analytics", "données"]):
        return "data"
    if any(k in r for k in ["fullstack", "full stack", "full-stack"]):
        return "fullstack"
    if any(k in r for k in ["backend", "back-end", "software", "api", "django", "fastapi"]):
        return "backend"
    # Default to ai for anything else (AI, ML, alternance générique, etc.)
    return "ai"


def build(
    lang: str = "fr",
    focus: str | None = None,
    role: str | None = None,
    company: str | None = None,
    headline: str | None = None,
    subtitle: str | None = None,
    contract: str = "alternance",
    offer_text: str | None = None,
    plan: dict | None = None,
    out: Path | str | None = None,
) -> Path:
    """
    Compile an adapted CV PDF.

    Parameters
    ----------
    lang    : 'fr' or 'en'
    focus   : one of ai | backend | mlops | data | fullstack  (auto-detected from role if None)
    role    : raw role title (used for focus detection if focus is None)
    company : company name (currently informational; reserved for future personalisation)
    headline: overrides the focus preset's role line, to match a posting's OWN title
    subtitle: overrides the focus preset's italic tagline
    contract: "alternance" (default) drops the "CDI, CDD ou alternance" menu from the header;
              "any" keeps it, for a CDI/CDD application where staying open is worth the line
    offer_text: the posting's own words. Drives WHICH projects survive and which skill rows lead,
              so the CV is selected for this employer rather than for a five-way focus bucket.
              Selection only — nothing is ever added to match a posting.

    Returns
    -------
    Path to the compiled PDF.
    """
    lang = (lang or "fr").lower()[:2]
    if focus is None:
        focus = _detect_focus(role or "")

    profiles = FOCUS_FR if lang == "fr" else FOCUS_EN
    profile = dict(profiles.get(focus, profiles["ai"]))
    # A focus preset names a JOB FAMILY; a posting names a JOB. They are often not the same word,
    # and the headline is the first line any screener reads. Printemps advertises "Data Scientist"
    # while --focus data renders "DATA ENGINEER & IA" — a different family, on an application
    # where the title is the strongest keyword there is. The override exists so a CV can carry the
    # posting's own words without inventing a focus preset per employer. The BLOCK SELECTION still
    # follows --focus: this changes what the CV is called, never what it claims.
    if not headline and (plan or {}).get("headline"):
        headline = clean_headline(plan["headline"])
    if not subtitle and (plan or {}).get("subtitle"):
        subtitle = plan["subtitle"]
    if headline and lang == "fr":
        headline = au_feminin(headline)
    if headline:
        profile["headline"] = escape_header_field(headline)
    if subtitle:
        profile["subtitle"] = escape_header_field(subtitle)

    # The rhythm goes on every CV — see RHYTHM_FR above. Checked by content rather than by
    # equality so an explicit --subtitle that already spells it out is not made to say it twice.
    stage = (contract or "").lower() == "stage"
    if not stage and "3j" not in profile["subtitle"] and "3 days" not in profile["subtitle"]:
        profile["subtitle"] += (r" {\color{mutedText}$\cdot$} "
                                + (RHYTHM_FR if lang == "fr" else RHYTHM_EN))
    # Le diplôme préparé et la durée — voir PROGRAMME_FR. Posés sur leur PROPRE ligne du
    # sous-titre : agglutinés au rythme, la ligne passait à trois faits et devenait illisible
    # au balayage, ce qui annule l'intérêt de les remonter.
    if "MLSD" not in profile["subtitle"]:
        programme = ((PROGRAMME_STAGE_FR if lang == "fr" else PROGRAMME_STAGE_EN) if stage
                     else (PROGRAMME_FR if lang == "fr" else PROGRAMME_EN))
        profile["subtitle"] = programme + r"\\" + profile["subtitle"]

    base_tex = DOCUMENTS_DIR / f"CV_Zineb_Meftah_{'FR' if lang == 'fr' else 'EN'}.tex"
    if not base_tex.exists():
        raise FileNotFoundError(f"Base .tex not found: {base_tex}")

    tex = base_tex.read_text(encoding="utf-8")

    # The base .tex files are kept identical to ~/candidature (see
    # project-candidature-docs). Their header block looks like:
    #
    #   {\headfont\fontsize{27pt}{30pt}\selectfont\bfseries ZINEB MEFTAH}\par\vspace{6pt}
    #   {\headfont\color{accent}\fontsize{12.5pt}{16pt}\selectfont\bfseries
    #     AI ENGINEER {\color{gold}$\cdot$} MLOPS {\color{gold}$\cdot$} DEEP LEARNING}\par\vspace{3pt}
    #   {\color{subtitleColor}\fontsize{9.5pt}{13pt}\selectfont\itshape
    #     Autonomous AI systems in production $\cdot$ M1 work-study ...}\par\vspace{4pt}
    #
    # The name line is never touched; we retarget the role line and the first
    # segment of the italic tagline (its availability/location tail is kept).

    subs = 0

    # 1. Role headline (the accent-coloured line under the name)
    tex, n = re.subn(
        r"(\\fontsize\{12\.5pt\}\{16pt\}\\selectfont\\bfseries\s*\n?\s*)(.*?)(\}\\par)",
        lambda m: m.group(1) + profile["headline"] + m.group(3),
        tex,
        count=1,
        flags=re.S,
    )
    subs += n

    # 2. Leading segment of the italic tagline, up to the first "$\cdot$"
    tex, n = re.subn(
        r"(\\fontsize\{9\.5pt\}\{13pt\}\\selectfont\\itshape\s*\n?\s*)(.*?)(\s*\$\\cdot\$)",
        lambda m: m.group(1) + profile["subtitle"] + m.group(3),
        tex,
        count=1,
        flags=re.S,
    )
    subs += n

    # 3. Contract menu — see CONTRACT_MENU_FR above.
    if (contract or "alternance").lower() != "any":
        menu = CONTRACT_MENU_FR if lang == "fr" else CONTRACT_MENU_EN
        if menu in tex:
            tex = tex.replace(" " + menu, "", 1) if (" " + menu) in tex else tex.replace(menu, "", 1)
        else:
            print("[cv_builder] WARNING: contract menu not found in the base .tex — "
                  "the header may still offer all three contract types.", file=sys.stderr)

    # Le corps du CV aussi : la ligne « Alternance sur 24 mois » de la Formation, et la date.
    if stage:
        tex = re.sub(r"^[ \t]*\\cvItem\{\\textbf\{(?:Alternance (?:recherchée )?sur 24 mois|(?:Seeking a )?24-month apprenticeship)\}.*\n", "", tex,
                     count=1, flags=re.M)
        tex = tex.replace("Disponible immédiatement", "Disponible dès le 15 avril 2027")
        tex = tex.replace("Available immediately", "Available from 15 April 2027")

    if subs < 2:
        print(
            f"[cv_builder] WARNING: only {subs}/2 header substitutions matched — "
            f"the base .tex layout has changed, the CV will not be role-adapted.",
            file=sys.stderr,
        )

    # 5. Write to a temp .tex file in the documents dir (tectonic needs local paths)
    # ⚠ UN NOM PAR CONSTRUCTION (2026-11-02). Le nom fixe `_cv_tmp_fr.tex` était partagé par
    #   toutes les constructions : quand elle lançait plusieurs packs à la suite, les compilations
    #   simultanées réécrivaient le .tex les unes des autres. Mesuré ce jour-là : 27 packs sur 29
    #   partageaient le CV d'une AUTRE offre, dont 10 un même CV de deux pages.
    job = f"_cv_tmp_{lang}_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    tmp_tex = DOCUMENTS_DIR / f"{job}.tex"
    # Une construction qui échoue laisse ses fichiers ; ceux de plus d'une heure ne peuvent
    # appartenir à aucune construction en cours (une construction dure moins de deux minutes).
    for vieux in DOCUMENTS_DIR.glob("_cv_tmp_*"):
        try:
            if vieux.stat().st_mtime < time.time() - 3600:
                vieux.unlink()
        except OSError:
            pass

    # 6. Compile with tectonic, retrying at tighter spacing until the content FITS on the page.
    if not shutil.which("tectonic"):
        raise RuntimeError(
            "tectonic not found. Install it:\n"
            "  macOS:  brew install tectonic\n"
            "  Linux:  cargo install tectonic   (or use the installer at tectonic-typesetting.github.io)"
        )

    compiled = DOCUMENTS_DIR / f"{job}.pdf"

    def _compile(source: str, fit: float):
        """Compile `source` at spacing `fit`; return (overflow_pt_or_None, tectonic_result)."""
        tmp_tex.write_text(
            source.replace(r"\providecommand{\cvFit}{1.0}",
                           r"\providecommand{\cvFit}{1.0}" + "\n"
                           + r"\renewcommand{\cvFit}{%s}" % fit, 1),
            encoding="utf-8")
        res = subprocess.run(
            # --print surfaces the \typeout line carrying the measured height.
            ["tectonic", "--print", "--outdir", str(DOCUMENTS_DIR), tmp_tex.name],
            capture_output=True, text=True, cwd=str(DOCUMENTS_DIR),
        )
        if res.returncode != 0:
            tmp_tex.unlink(missing_ok=True)
            print("[cv_builder] tectonic stderr:", res.stderr[-800:], file=sys.stderr)
            raise RuntimeError(f"tectonic failed (exit {res.returncode})")
        if not compiled.exists():
            tmp_tex.unlink(missing_ok=True)
            raise FileNotFoundError(f"Expected compiled PDF not found: {compiled}")
        return tex_overflow(res.stdout + res.stderr), res

    # Fit the page. The INVARIANT is unchanged — content is never dropped while spacing alone
    # would do — but the search order is inverted, because the old one was quadratic. It swept
    # all five FIT_STEPS before dropping anything, then swept them all again after each drop:
    # ~25 tectonic runs, 2min30 for the single-column CV. Every one of those sweeps was already
    # doomed whenever the overflow exceeded what spacing can recover.
    #
    # Instead: compile ONCE at the tightest spacing and drop only while even that does not fit
    # (so a block is dropped strictly later than before, never earlier), then walk the spacing
    # back out to the LOOSEST setting that still fits, so the CV is not needlessly crammed.
    # ~7 runs for the same result. This matters off the Mac: /daily-agent rebuilds the CV for
    # every follow-up attachment on a 1GB e2-micro.
    kw = offer_keywords(offer_text or "")
    plan = plan or {}
    lead = []
    if plan.get("skills_order"):
        tex, lead = apply_skill_order(tex, plan["skills_order"])
        if lead:
            print(f"[cv_builder] skills ordered by the plan — leading with {' '.join(lead)}")
    elif kw:
        tex, lead = reorder_skills(tex, kw)
        if lead:
            print(f"[cv_builder] skills reordered for this offer — leading with {' '.join(lead)}")
    # LA PAGE EST FIXE : QUAND ELLE DÉBORDE, ON SUPPRIME CE QUI A LE MOINS DE VALEUR POUR CETTE
    # CANDIDATURE — son instruction du 2026-10-06. Jusque-là le seul candidat au sacrifice était
    # un PROJET, donc « le moins de valeur » ne pouvait pas être choisi : une réécriture ne
    # pouvait jamais perdre. On garde donc l'état d'AVANT les réécritures, pour pouvoir y revenir.
    # Les compétences que l'annonce demande et qu'on n'est pas sûr qu'elle ait — sa décision du
    # 2026-10-06. Posées AVANT l'ordre des lignes, pour qu'elles participent au classement.
    if offer_text:
        ajouts = offer_skills_to_add(tex, offer_text, company or "")
        if ajouts:
            tex = add_offer_skills(tex, ajouts, lang)
            print(f"[cv_builder] ⚠ {len(ajouts)} compétence(s) AJOUTÉE(S) depuis l'annonce, non "
                  f"attestée(s) dans son dossier : {', '.join(ajouts)}", file=sys.stderr)
            print("[cv_builder]   → à savoir défendre en entretien, ou à retirer du CV",
                  file=sys.stderr)

    avant_reecriture, reecritures = tex, []
    if plan.get("bullets"):
        tex, refus = apply_bullets(tex, plan["bullets"])
        reecritures.append("puces")
        n = len(plan["bullets"]) - len(refus)
        print(f"[cv_builder] {n} bullet group(s) rewritten for this posting")
        for r in refus:
            print(f"[cv_builder] bullets REFUSED — {r}")
    if plan.get("profil"):
        tex, why = apply_profil(tex, plan["profil"])
        print("[cv_builder] profile rewritten for this posting" if not why
              else f"[cv_builder] proposed profile REFUSED ({why}) — original kept")
        if not why:
            reecritures.append("profil")

    source, dropped = tex, []
    tightest = FIT_STEPS[-1]

    overflow, _ = _compile(source, tightest)
    while overflow is not None and overflow > 0:
        nxt = next((b for b in plan_drop_order(source, plan.get("sacrifice") or [], focus, kw)
                    if b["id"] not in dropped), None)
        if nxt is None:
            tmp_tex.unlink(missing_ok=True)
            compiled.unlink(missing_ok=True)
            raise RuntimeError(
                f"CV still overflows by {overflow:.0f}pt (~{overflow / 28.45:.1f}cm) with every "
                f"droppable block removed and spacing at {tightest:.2f}.\n"
                "The main column is a fixed-height minipage, so the excess is drawn BELOW the page "
                "edge and is invisible — still in the PDF text layer, which is why this went "
                "unnoticed while every attached CV was missing its last section.\n"
                "Refusing to ship a truncated CV: shorten a bullet in the .tex and rebuild."
            )
        # ⚠ UNE RÉÉCRITURE VAUT MOINS QU'UN PROJET QUE LE PLAN VOULAIT GARDER. Annuler une
        # réécriture ne coûte qu'une nuance de vocabulaire — le texte d'origine reste, et il
        # est bon. Supprimer un projet coûte une preuve entière. Donc avant de toucher à un
        # bloc que le plan n'avait PAS mis dans sa liste à sacrifier, on revient aux phrases
        # d'origine. Mesuré sur un pack VO2 : le plan voulait mener sur LeRobot (seul projet où
        # elle a travaillé des modèles de diffusion, mot écrit dans l'annonce) et ses propres
        # réécritures l'ont supprimé.
        if reecritures and nxt["id"] not in {str(x) for x in (plan.get("sacrifice") or [])}:
            print(f"[cv_builder] page pleine : on annule les réécritures ({', '.join(reecritures)}) "
                  f"plutôt que de supprimer '{nxt['id']}', que le plan voulait garder",
                  file=sys.stderr)
            source = avant_reecriture
            for d in dropped:
                source = strip_block(source, d)
            reecritures = []
            overflow, _ = _compile(source, tightest)
            continue
        print(f"[cv_builder] still {overflow:.0f}pt over — dropping '{nxt['id']}' "
              f"(least relevant to --focus {focus})", file=sys.stderr)
        # ⚠ QUAND L'AUTO-FIT CONTREDIT LE PLAN, IL DOIT LE DIRE. Mesuré le 2026-10-06 sur un
        # pack VO2 réel : le plan disait « on met en avant le profil recherche (GE HealthCare,
        # research-hf, lerobot) », et lerobot a été supprimé pour tenir sur la page — en
        # silence. Le modèle ne sait pas que ses réécritures de puces et de profil consomment
        # la place des projets qu'il veut montrer ; l'arbitrage lui échappe donc entièrement,
        # et sans ce message personne ne voit que son intention a été renversée.
        if plan and nxt["id"] not in {str(x) for x in (plan.get("sacrifice") or [])}:
            print(f"[cv_builder] ⚠ '{nxt['id']}' n'était PAS dans la liste à sacrifier du plan — "
                  f"la page a imposé ce que le plan ne voulait pas", file=sys.stderr)
        dropped.append(nxt["id"])
        source = strip_block(source, nxt["id"])
        overflow, _ = _compile(source, tightest)

    # It fits at the tightest spacing. Give the page its air back: the loosest step that holds.
    chosen = tightest
    for fit in FIT_STEPS:                      # loosest first
        if fit == tightest:
            break
        over, _ = _compile(source, fit)
        if over is None or over <= 0:
            chosen = fit
            break
    if chosen != tightest:                     # the winning run was not the last compiled
        _compile(source, chosen)

    if dropped:
        print(f"[cv_builder] omitted for --focus {focus}: {', '.join(dropped)} "
              f"(would not fit on one page)")
    if chosen != FIT_STEPS[0]:
        print(f"[cv_builder] tightened spacing to {chosen:.2f} to fit the page")

    tmp_tex.unlink(missing_ok=True)

    # Rename to final path. `out` donne à chaque appelant SON fichier : relire le
    # `_custom.pdf` commun après coup, c'est relire celui de la construction suivante.
    final = (Path(out) if out else
             DOCUMENTS_DIR / f"CV_Zineb_Meftah_{'FR' if lang == 'fr' else 'EN'}_custom.pdf")
    final.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(compiled), str(final))

    print(f"[cv_builder] compiled → {final}")
    return final


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _plan(args) -> dict:
    """Le plan du modèle, s'il y en a un. Illisible ou absent -> comportement déterministe."""
    path = getattr(args, "plan", None)
    if not path:
        return {}
    try:
        return json.loads(Path(path).read_text(encoding="utf-8")) or {}
    except Exception as exc:
        print(f"[cv_builder] plan ignoré ({exc}) — sélection déterministe")
        return {}


def _offer_text(args) -> str:
    """Posting text from --offer (a file) or --offer-text (inline). Empty if neither."""
    if getattr(args, "offer", ""):
        pth = _P(args.offer) if "_P" in globals() else Path(args.offer)
        return pth.read_text(encoding="utf-8", errors="replace")
    return getattr(args, "offer_text", "") or ""


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build role-adapted CV PDF from LaTeX source")
    parser.add_argument("--lang", default="fr", choices=["fr", "en"])
    parser.add_argument("--focus", choices=["ai", "backend", "mlops", "data", "fullstack"],
                        help="Role focus (auto-detected from --role if omitted)")
    parser.add_argument("--role", default="", help="Raw role title (used for focus detection)")
    parser.add_argument("--company", default="", help="Company name (informational)")
    parser.add_argument("--headline", default="",
                        help="Override the role line, e.g. \"DATA SCIENTIST & IA\" — use the "
                             "posting's own job title; block selection still follows --focus")
    parser.add_argument("--subtitle", default="", help="Override the italic tagline")
    parser.add_argument("--plan", default="", metavar="PATH",
                        help="JSON produit par le modèle : en-tête, paragraphe de profil, ordre "
                             "des compétences et ordre de sacrifice des projets. Il ne peut que "
                             "CHOISIR et ORDONNER — un terme absent de son dossier est refusé")
    parser.add_argument("--offer", default="", metavar="PATH",
                        help="file containing the posting's text — selects the projects and "
                             "skill rows that match what THIS employer asked for")
    parser.add_argument("--offer-text", default="", metavar="TEXT",
                        help="the posting's text inline, instead of --offer")
    parser.add_argument("--contract", default="alternance", choices=["alternance", "any", "stage"],
                        help="alternance (default) drops the 'CDI, CDD ou alternance' menu from "
                             "the header; 'any' keeps it for a CDI/CDD application")
    parser.add_argument("--out", default="", metavar="PATH",
                        help="write the PDF here instead of the shared documents/…_custom.pdf "
                             "(required when several builds may run at once)")
    args = parser.parse_args(argv)

    try:
        path = build(lang=args.lang, focus=args.focus, role=args.role, company=args.company,
                     headline=args.headline or None, subtitle=args.subtitle or None,
                     contract=args.contract, offer_text=_offer_text(args),
                     plan=_plan(args), out=args.out or None)
        print(f"✅  {path}")
        return 0
    except Exception as e:
        print(f"❌  {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
