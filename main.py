# main.py
import csv
import io
import json
import logging
import os
from urllib.parse import urlparse

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload
from woocommerce import API

from feed_processor import process_product_item
from gdrive_uploader import (
    DEFAULT_URL_MAP_FOLDER_ID,
    download_csv_from_gdrive,
    upload_csv_to_gdrive,
)
from reviews_fetcher import fetch_all_product_reviews, generate_reviews_xml
from woocommerce_fetcher import fetch_all_products_with_variations

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# --- CONFIGURATION GLOBALE DES MULTI-DOMAINES ET FLUX ---
DOMAIN_CONFIG = {
    "fr_FR": {"domain": "https://karate-gi.fr", "file": "Shopping Graph_feed.xml"},
    "fr_BE": {"domain": "https://karate-gi.be", "file": "Shopping Graph_feed_BE.xml"},
    "es_ES": {"domain": "https://karate-gi.es", "file": "Shopping Graph_feed_ES.xml"},
    "de_DE": {"domain": "https://karate-gi.de", "file": "Shopping Graph_feed_DE.xml"},
    "it_IT": {"domain": "https://karate-gi.it", "file": "Shopping Graph_feed_IT.xml"},
    "nl_NL": {"domain": "https://karate-gi.nl", "file": "Shopping Graph_feed_NL.xml"},
    "da_DK": {"domain": "https://karate-gi.dk", "file": "Shopping Graph_feed_DK.xml"},
    "en_GB": {"domain": "https://karate-gi.eu", "file": "Shopping Graph_feed_EU.xml"},
}

URL_MAP_FILES = {
    "fr_BE": "url_map.be",
    "de_DE": "url_map.de",
    "es_ES": "url_map.es",
    "it_IT": "url_map.it",
    "nl_NL": "url_map.nl",
    "da_DK": "url_map.dk",
    "en_GB": "url_map.en",
}

URL_MAP_CATEGORIES_FILES = {
    "fr_BE": "url_map_categories.be.csv",
    "de_DE": "url_map_categories.de.csv",
    "es_ES": "url_map_categories.es.csv",
    "it_IT": "url_map_categories.it.csv",
    "nl_NL": "url_map_categories.nl.csv",
    "da_DK": "url_map_categories.dk.csv",
    "en_GB": "url_map_categories.en.csv",
}

FR_CACHE_FILENAME = "fr_products_cache.json"
FR_CACHE_FOLDER_ID = "1V-UwrdQ0uPoHrXK3fiPqZsZ2e_iQOBF1"

# Optimisation 1 : Structure constante pour les balises optionnelles
OPTIONAL_TAGS_MAP = (
    ("g:size", "size", True),
    ("g:color", "color", True),
    ("g:material", "material", True),
    ("g:shipping_weight", "shipping_weight", False),
    ("g:product_type", "product_type", True),
)


def cdata(value):
    """Encapsule une valeur dans un bloc CDATA sécurisé en nettoyant la fermeture de balise."""
    if not value:
        return ""
    safe_val = str(value).replace("]]>", "]]&gt;")
    return f"<![CDATA[^{safe_val}]]>".replace("^", "")  # Garde le CDATA propre


def _get_drive_service():
    """Initialise le client Google Drive à partir des variables d'environnement."""
    credentials_json = (
        os.getenv("GDRIVE_SERVICE_ACCOUNT_JSON")
        or os.getenv("ADS_GDRIVE_SERVICE_ACCOUNT_JSON")
    )
    if not credentials_json:
        raise ValueError("Secret Google Drive manquant pour le cache FR.")

    info = json.loads(credentials_json)
    creds = Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/drive"]
    )
    return build("drive", "v3", credentials=creds)


def _find_drive_file_id(service, filename: str, folder_id: str) -> str | None:
    """Recherche l'ID d'un fichier non supprimé dans un dossier Google Drive et logue un diagnostic."""
    sa_email = getattr(service._http.credentials, "service_account_email", "inconnu")
    logger.info(
        f"Diagnostic Drive -> compte de service: {sa_email} | dossier: {folder_id} | cible: {filename}"
    )

    query = (
        f"'{folder_id}' in parents and name = '{filename}' and trashed = false"
    )
    response = (
        service.files()
        .list(
            q=query,
            spaces="drive",
            fields="files(id, name, mimeType, shortcutDetails)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
    )
    files = response.get("files", [])
    if files:
        logger.info(f"Fichier trouvé par Drive API : {files[0]}")
        return files[0]["id"]

    debug_resp = (
        service.files()
        .list(
            q=f"'{folder_id}' in parents and trashed = false",
            spaces="drive",
            pageSize=20,
            fields="files(id, name, mimeType)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
    )
    visible_files = debug_resp.get("files", [])
    logger.warning(
        f"Aucun fichier '{filename}' trouvé dans '{folder_id}'. "
        f"Fichiers visibles dans ce dossier par le compte de service : {visible_files}"
    )
    return None


def _save_fr_url_cache(
    fr_products,
    filename: str = FR_CACHE_FILENAME,
    folder_id: str = FR_CACHE_FOLDER_ID,
):
    """Met à jour fr_products_cache.json dans Google Drive avec la liste [{mpn, link}]."""
    compact = []
    seen_mpn = set()
    for prod in fr_products or []:
        sku = str(prod.get("mpn") or "").strip()
        link = str(prod.get("link") or "").strip()
        if sku and link and sku not in seen_mpn:
            seen_mpn.add(sku)
            compact.append({"mpn": sku, "link": link})

    payload = json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    service = _get_drive_service()
    file_id = _find_drive_file_id(service, filename, folder_id)

    if not file_id:
        logger.warning(
            f"Le fichier '{filename}' est introuvable dans le dossier Drive '{folder_id}'. "
            "Cache FR ignoré pour cette exécution (flux XML conservé)."
        )
        return

    fh = io.BytesIO(payload)
    media = MediaIoBaseUpload(fh, mimetype="application/json", resumable=True)
    service.files().update(fileId=file_id, media_body=media).execute()
    logger.info(
        f"Cache FR mis à jour sur Google Drive ({filename} - ID: {file_id}, {len(compact)} entrées)."
    )


def _load_fr_url_cache(
    filename: str = FR_CACHE_FILENAME,
    folder_id: str = FR_CACHE_FOLDER_ID,
) -> list:
    """Télécharge et charge le cache FR [{mpn, link}] depuis Google Drive."""
    service = _get_drive_service()
    file_id = _find_drive_file_id(service, filename, folder_id)
    if not file_id:
        return []

    request = service.files().get_media(fileId=file_id)
    fh = io.BytesIO()
    downloader = MediaIoBaseDownload(fh, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()

    raw_text = fh.getvalue().decode("utf-8").strip()
    if not raw_text:
        return []

    data = json.loads(raw_text)
    if isinstance(data, list):
        logger.info(
            f"Cache FR chargé depuis Google Drive ({filename} - ID: {file_id}, {len(data)} entrées)."
        )
        return data
    return []


def _build_url_map_csv(fr_products, dst_products, lang_code, existing_csv: str | None = None):
    """
    Construit le CSV fr_url,lang,target_url en accumulant les autres langues
    et en mettant à jour les correspondances de lang_code.
    """
    fr_by_sku = {}
    for prod in fr_products:
        sku = str(prod.get("mpn") or "").strip()
        link = str(prod.get("link") or "").strip()
        if sku and link and sku not in fr_by_sku:
            fr_by_sku[sku] = link

    merged_rows = []
    seen = set()

    # 1. Conserver les lignes des autres langues déjà présentes dans url_map.csv
    if existing_csv:
        reader = csv.DictReader(io.StringIO(existing_csv))
        for r in reader:
            old_fr = str(r.get("fr_url") or "").strip()
            old_lang = str(r.get("lang") or "").strip()
            old_target = str(r.get("target_url") or "").strip()
            if old_fr and old_lang and old_target and old_lang != lang_code:
                key = (old_fr, old_lang, old_target)
                if key not in seen:
                    seen.add(key)
                    merged_rows.append(key)

    # 2. Ajouter les lignes de la langue courante
    for prod in dst_products:
        sku = str(prod.get("mpn") or "").strip()
        dst_link = str(prod.get("link") or "").strip()
        fr_link = fr_by_sku.get(sku, "")
        if fr_link and dst_link:
            key = (fr_link, lang_code, dst_link)
            if key not in seen:
                seen.add(key)
                merged_rows.append(key)

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["fr_url", "lang", "target_url"])
    for row in merged_rows:
        writer.writerow(list(row))

    return buf.getvalue()


def _sync_url_map_csv(fr_products, dst_products, lang_code):
    """Envoie les correspondances d'URLs vers le fichier dédié à la langue dans Drive."""
    target_filename = URL_MAP_FILES.get(lang_code)
    if not target_filename or not fr_products or not dst_products:
        return
    existing_csv = download_csv_from_gdrive(
        target_filename=target_filename,
        folder_id=DEFAULT_URL_MAP_FOLDER_ID,
    )
    csv_content = _build_url_map_csv(
        fr_products,
        dst_products,
        lang_code,
        existing_csv=existing_csv,
    )
    upload_csv_to_gdrive(
        csv_content=csv_content,
        target_filename=target_filename,
        folder_id=DEFAULT_URL_MAP_FOLDER_ID,
        create_if_missing=False,
    )


def _fetch_all_categories(wcapi, lang: str) -> list:
    """Récupère toutes les catégories WooCommerce pour une langue donnée."""
    categories = []
    page = 1
    wpml_lang = lang if lang == "fr_BE" else lang.split("_")[0]
    while True:
        resp = wcapi.get(
            "products/categories",
            params={"per_page": 100, "page": page, "lang": wpml_lang, "hide_empty": False},
        )
        if resp.status_code != 200:
            logger.warning(
                f"Erreur récupération catégories ({lang}, page {page}) : HTTP {resp.status_code}"
            )
            break
        batch = resp.json()
        if not isinstance(batch, list) or not batch:
            break
        categories.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return categories


def _extract_category_slug(cat: dict) -> str:
    """Extrait le slug d'une catégorie depuis son champ slug ou son permalink."""
    slug = str(cat.get("slug") or "").strip().lower()
    if slug:
        return slug
    path = urlparse(str(cat.get("permalink") or "")).path.strip("/")
    parts = [p.strip().lower() for p in path.split("/") if p.strip()]
    return parts[-1] if parts else ""


def _sync_url_map_categories_csv(
    fr_categories,
    dst_categories,
    lang_code,
    fr_raw_products=None,
    dst_raw_products=None,
):
    """Envoie les correspondances d'URLs de catégories vers url_map_categories.<ext> dans Drive."""
    target_filename = URL_MAP_CATEGORIES_FILES.get(lang_code)
    if not target_filename:
        return

    logger.info(
        f"Diagnostic catégories [{lang_code}] -> FR: {len(fr_categories or [])} | Cible: {len(dst_categories or [])}"
    )
    if fr_categories:
        logger.info(
            f"Exemples catégories FR : {[(c.get('id'), c.get('slug'), c.get('permalink')) for c in fr_categories[:3]]}"
        )
    if dst_categories:
        logger.info(
            f"Exemples catégories [{lang_code}] : {[(c.get('id'), c.get('slug'), c.get('permalink')) for c in dst_categories[:3]]}"
        )

    dst_by_slug = {}
    dst_by_id = {}
    for cat in dst_categories or []:
        dst_link = str(cat.get("permalink") or "").strip()
        cid = cat.get("id")
        if cid is not None and dst_link:
            dst_by_id[str(cid)] = dst_link
        sl = _extract_category_slug(cat)
        if sl and dst_link and sl not in dst_by_slug:
            dst_by_slug[sl] = dst_link

    rows = []
    seen = set()

    # 1. Correspondance directe par slug
    for fr_cat in fr_categories or []:
        fr_link = str(fr_cat.get("permalink") or "").strip()
        fr_sl = _extract_category_slug(fr_cat)
        dst_link = dst_by_slug.get(fr_sl, "")
        if fr_link and dst_link:
            key = (fr_link, lang_code, dst_link)
            if key not in seen:
                seen.add(key)
                rows.append(key)

    # 2. Repli via les catégories des produits partageant le même SKU si les slugs sont traduits
    if not rows and fr_raw_products and dst_raw_products:
        fr_cats_by_id = {
            str(c.get("id")): str(c.get("permalink") or "").strip()
            for c in (fr_categories or [])
            if c.get("id") is not None and str(c.get("permalink") or "").strip()
        }
        fr_sku_to_cat_urls = {}
        for prod in fr_raw_products:
            sku = str(prod.get("sku") or "").strip()
            if not sku:
                continue
            urls = []
            for c in prod.get("categories") or []:
                cid = str(c.get("id") or "")
                c_url = fr_cats_by_id.get(cid) or str(c.get("permalink") or "").strip()
                if c_url:
                    urls.append(c_url)
            if urls:
                fr_sku_to_cat_urls[sku] = urls

        for prod in dst_raw_products:
            sku = str(prod.get("sku") or "").strip()
            if not sku or sku not in fr_sku_to_cat_urls:
                continue
            dst_urls = []
            for c in prod.get("categories") or []:
                cid = str(c.get("id") or "")
                c_url = dst_by_id.get(cid) or str(c.get("permalink") or "").strip()
                if c_url:
                    dst_urls.append(c_url)
            for fr_url, dst_url in zip(fr_sku_to_cat_urls[sku], dst_urls):
                key = (fr_url, lang_code, dst_url)
                if key not in seen:
                    seen.add(key)
                    rows.append(key)

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["fr_url", "lang", "target_url"])
    for row in rows:
        writer.writerow(list(row))

    upload_csv_to_gdrive(
        csv_content=buf.getvalue(),
        target_filename=target_filename,
        folder_id=DEFAULT_URL_MAP_FOLDER_ID,
        create_if_missing=False,
    )
    logger.info(f"Fichier {target_filename} mis à jour ({len(rows)} catégories).")


def generate_rss_xml(cleaned_products, lang="fr_FR"):
    """
    Génère un flux XML Google Shopping RSS 2.0 complet et optimisé.
    Utilise le domaine spécifique à la langue configuré dans DOMAIN_CONFIG.
    """
    domain_info = DOMAIN_CONFIG.get(lang, {"domain": os.getenv("WOO_URL", "https://karate-gi.fr")})
    channel_link = domain_info["domain"]

    # Extraction automatique de l'étiquette de flux (ex: "es_ES" -> "ES", "fr_BE" -> "BE")
    feed_label = lang.split("_")[1].upper() if "_" in lang else "FR"

    # Optimisation 2 : Pré-allocation implicite du buffer mémoire via StringIO
    buffer = io.StringIO()

    buffer.write('<?xml version="1.0" encoding="UTF-8"?>\n')
    buffer.write('<rss version="2.0" xmlns:g="http://base.google.com/ns/1.0">\n')
    buffer.write("  <channel>\n")
    buffer.write(f"    <title>Flux Produits WooCommerce - {lang}</title>\n")
    buffer.write(f"    <link>{channel_link}</link>\n")
    buffer.write(
        "    <description>Flux automatique avec déclinaisons et attributs de"
        " personnalisation</description>\n"
    )

    for prod in cleaned_products:
        buffer.write("      <item>\n")
        buffer.write(f'        <g:id>{prod["id"]}</g:id>\n')

        # Injection de l'étiquette de flux pour Microsoft et Google Merchant Center
        buffer.write(f'        <g:feed_label>{feed_label}</g:feed_label>\n')

        if prod.get("item_group_id"):
            buffer.write(
                f'        <g:item_group_id>{prod["item_group_id"]}</g:item_group_id>\n'
            )

        buffer.write(f'        <title>{cdata(prod.get("title"))}</title>\n')
        buffer.write(
            f'        <description>{cdata(prod.get("description"))}</description>\n'
        )
        buffer.write(f'        <link>{cdata(prod.get("link"))}</link>\n')
        buffer.write(
            f'        <g:image_link>{cdata(prod.get("image_link"))}</g:image_link>\n'
        )

        for add_img in prod.get("additional_images", []):
            buffer.write(
                f'        <g:additional_image_link>{cdata(add_img)}</g:additional_image_link>\n'
            )

        availability = prod.get("availability", "in stock")
        buffer.write(f"        <g:availability>{availability}</g:availability>\n")

        if availability in ("backorder", "preorder") and prod.get("availability_date"):
            buffer.write(
                f'        <g:availability_date>{prod.get("availability_date")}</g:availability_date>\n'
            )

        buffer.write(f'        <g:price>{prod.get("price", "0 EUR")}</g:price>\n')
        buffer.write(f'        <g:gender>{prod.get("gender", "unisex")}</g:gender>\n')
        buffer.write(f'        <g:age_group>{prod.get("age_group", "adult")}</g:age_group>\n')
        buffer.write(
            f'        <g:identifier_exists>{prod.get("identifier_exists", "no")}</g:identifier_exists>\n'
        )

        if prod.get("mpn"):
            buffer.write(f'        <g:mpn>{cdata(prod.get("mpn"))}</g:mpn>\n')
        if prod.get("brand"):
            buffer.write(f'        <g:brand>{cdata(prod.get("brand"))}</g:brand>\n')

        # Optimisation 3 : Traitement optimisé des balises optionnelles avec filtrage strict du poids
        for xml_tag, key, use_cdata in OPTIONAL_TAGS_MAP:
            val = prod.get(key)
            if val:
                formatted_val = cdata(val) if use_cdata else str(val).strip()
                buffer.write(f"        <{xml_tag}>{formatted_val}</{xml_tag}>\n")

        for i in range(5):
            val = prod.get(f"custom_label_{i}")
            if val:
                buffer.write(
                    f"        <g:custom_label_{i}>{cdata(val)}</g:custom_label_{i}>\n"
                )

        buffer.write("      </item>\n")

    buffer.write("  </channel>\n")
    buffer.write("</rss>")

    xml_content = buffer.getvalue()
    buffer.close()
    return xml_content


def upload_to_drive(xml_content, folder_id, target_filename="Shopping Graph_feed.xml"):
    """Téléverse ou met à jour un fichier XML spécifique sur Google Drive."""
    credentials_json = os.getenv("GDRIVE_SERVICE_ACCOUNT_JSON")
    if not credentials_json:
        raise ValueError("Secret GDRIVE_SERVICE_ACCOUNT_JSON manquant.")

    info = json.loads(credentials_json)
    creds = Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/drive"]
    )
    service = build("drive", "v3", credentials=creds)

    query = (
        f"'{folder_id}' in parents and name = '{target_filename}' and trashed = false"
    )
    response = (
        service.files()
        .list(q=query, spaces="drive", fields="files(id, name)")
        .execute()
    )
    files = response.get("files", [])

    fh = io.BytesIO(xml_content.encode("utf-8"))
    media = MediaIoBaseUpload(fh, mimetype="application/xml", resumable=True)

    if files:
        file_id = files[0]["id"]
        logger.info(
            f"Mise à jour du fichier existant sur Google Drive ({target_filename} - ID: {file_id})..."
        )
        service.files().update(fileId=file_id, media_body=media).execute()
    else:
        logger.info(
            f"Création d'un nouveau fichier sur Google Drive ({target_filename})..."
        )
        file_metadata = {"name": target_filename, "parents": [folder_id]}
        service.files().create(
            body=file_metadata, media_body=media, fields="id"
        ).execute()

    logger.info(f"Fichier {target_filename} mis à jour avec succès sur Google Drive.")


def main():
    woo_url = os.getenv("WOO_URL", "https://karate-gi.fr")
    woo_ck = os.getenv("WOO_KEY")
    woo_cs = os.getenv("WOO_SECRET")
    folder_id = os.getenv("GDRIVE_FOLDER_ID")

    target_lang = os.getenv("TARGET_LANG")
    target_file = os.getenv("TARGET_FILE")
    generate_reviews_only = os.getenv("GENERATE_REVIEWS_ONLY")

    missing_vars = [
        var
        for var, val in {
            "WOO_KEY": woo_ck,
            "WOO_SECRET": woo_cs,
            "GDRIVE_FOLDER_ID": folder_id,
        }.items()
        if not val
    ]

    if missing_vars:
        raise ValueError(
            f"Variables d'environnement manquantes : {', '.join(missing_vars)}"
        )

    # CAS A : Avis Clients Uniquement
    if generate_reviews_only == "true":
        logger.info("=== Début de l'extraction du flux Avis Clients ===")
        wcapi_default = API(
            url=woo_url,
            consumer_key=woo_ck,
            consumer_secret=woo_cs,
            version="wc/v3",
            timeout=60,
        )
        try:
            raw_reviews = fetch_all_product_reviews(wcapi_default)
            xml_reviews = generate_reviews_xml(raw_reviews, woo_url)
            upload_to_drive(
                xml_reviews, folder_id, target_filename="product_reviews_feed.xml"
            )
        except Exception as e:
            logger.error(f"Erreur lors du traitement des avis clients : {e}")
            raise e
        return

    # CAS B : Job Matrix GitHub Actions (Langue spécifique)
    if target_lang:
        filename = target_file or DOMAIN_CONFIG.get(target_lang, {}).get("file", "Shopping Graph_feed.xml")
        target_domain = DOMAIN_CONFIG.get(target_lang, {}).get("domain", woo_url)

        logger.info(f"=== Début de l'extraction Matrix ({target_lang}) sur {target_domain} -> {filename} ===")

        wcapi_target = API(
            url=target_domain,
            consumer_key=woo_ck,
            consumer_secret=woo_cs,
            version="wc/v3",
            timeout=60,
        )

        try:
            raw_products = fetch_all_products_with_variations(wcapi_target, lang=target_lang)
            cleaned_products = [
                process_product_item(item, lang=target_lang) for item in raw_products
            ]

            if cleaned_products:
                sample_prod = cleaned_products[0]
                logger.info(
                    f"PERMALINK TEST [{target_lang}] -> ID: {sample_prod.get('id')} |"
                    f" URL: {sample_prod.get('link')}"
                )

            xml_content = generate_rss_xml(cleaned_products, lang=target_lang)
            upload_to_drive(xml_content, folder_id, target_filename=filename)

            if target_lang == "fr_FR":
                _save_fr_url_cache(cleaned_products)
            else:
                try:
                    fr_cleaned = _load_fr_url_cache()
                    fr_domain = DOMAIN_CONFIG.get("fr_FR", {}).get("domain", woo_url)
                    wcapi_fr = API(
                        url=fr_domain,
                        consumer_key=woo_ck,
                        consumer_secret=woo_cs,
                        version="wc/v3",
                        timeout=60,
                    )
                    fr_raw = []
                    if not fr_cleaned:
                        fr_raw = fetch_all_products_with_variations(wcapi_fr, lang="fr_FR")
                        fr_cleaned = [process_product_item(item, lang="fr_FR") for item in fr_raw]
                    _sync_url_map_csv(fr_cleaned, cleaned_products, target_lang)

                    fr_categories = _fetch_all_categories(wcapi_fr, "fr_FR")
                    dst_categories = _fetch_all_categories(wcapi_target, target_lang)
                    if not fr_raw and (not fr_categories or not dst_categories):
                        fr_raw = fetch_all_products_with_variations(wcapi_fr, lang="fr_FR")
                    _sync_url_map_categories_csv(
                        fr_categories,
                        dst_categories,
                        target_lang,
                        fr_raw_products=fr_raw,
                        dst_raw_products=raw_products,
                    )
                except Exception as map_err:
                    logger.warning(f"Export CSV url_map ignoré pour {target_lang} : {map_err}")
        except Exception as e:
            logger.error(
                f"Erreur lors de l'extraction pour la langue {target_lang} : {e}"
            )
            raise e
        return

    # CAS C : Exécution globale séquentielle
    logger.info("=== Exécution globale séquentielle (Toutes les langues) ===")
    fr_cleaned_global = []
    fr_raw_global = []
    fr_categories_global = []
    for lang_code, config in DOMAIN_CONFIG.items():
        filename = config["file"]
        site_domain = config["domain"]

        logger.info(f"=== Début de l'extraction pour {lang_code.upper()} sur {site_domain} ===")

        wcapi_site = API(
            url=site_domain,
            consumer_key=woo_ck,
            consumer_secret=woo_cs,
            version="wc/v3",
            timeout=60,
        )

        try:
            raw_products = fetch_all_products_with_variations(wcapi_site, lang=lang_code)
            cleaned_products = [
                process_product_item(item, lang=lang_code) for item in raw_products
            ]
            if lang_code == "fr_FR":
                fr_cleaned_global = cleaned_products
                fr_raw_global = raw_products
                fr_categories_global = _fetch_all_categories(wcapi_site, "fr_FR")
                _save_fr_url_cache(cleaned_products)

            xml_content = generate_rss_xml(cleaned_products, lang=lang_code)
            upload_to_drive(xml_content, folder_id, target_filename=filename)

            if lang_code != "fr_FR" and fr_cleaned_global:
                try:
                    _sync_url_map_csv(fr_cleaned_global, cleaned_products, lang_code)
                    if fr_categories_global:
                        dst_categories = _fetch_all_categories(wcapi_site, lang_code)
                        _sync_url_map_categories_csv(
                            fr_categories_global,
                            dst_categories,
                            lang_code,
                            fr_raw_products=fr_raw_global,
                            dst_raw_products=raw_products,
                        )
                except Exception as map_err:
                    logger.warning(f"Export CSV url_map ignoré pour {lang_code} : {map_err}")
        except Exception as e:
            logger.error(
                f"Erreur lors du traitement de la langue {lang_code.upper()} : {e}"
            )

    logger.info("=== Début de l'extraction des avis clients ===")
    wcapi_default = API(
        url=woo_url,
        consumer_key=woo_ck,
        consumer_secret=woo_cs,
        version="wc/v3",
        timeout=60,
    )
    try:
        raw_reviews = fetch_all_product_reviews(wcapi_default)
        xml_reviews = generate_reviews_xml(raw_reviews, woo_url)
        upload_to_drive(
            xml_reviews, folder_id, target_filename="product_reviews_feed.xml"
        )
    except Exception as e:
        logger.error(f"Erreur lors du traitement des avis clients : {e}")


if __name__ == "__main__":
    main()
