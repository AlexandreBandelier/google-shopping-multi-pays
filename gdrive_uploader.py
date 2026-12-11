# gdrive_uploader.py
import io
import json
import os

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload, MediaIoBaseUpload

DEFAULT_URL_MAP_FOLDER_ID = "1oQtSR0I-6DQSL5C6naBmx2Dv81hygigL"
SCOPES = ["https://www.googleapis.com/auth/drive"]


def _build_drive_service(service_account_json_str: str):
    """Construit le client Google Drive v3 à partir d'une chaîne JSON de compte de service."""
    if not service_account_json_str:
        raise ValueError("La chaîne JSON du compte de service Google Cloud est vide.")
    account_info = json.loads(service_account_json_str)
    creds = Credentials.from_service_account_info(account_info, scopes=SCOPES)
    return build("drive", "v3", credentials=creds)


def resolve_ads_service_account_json(
    primary_env_var: str = "ADS_GDRIVE_SERVICE_ACCOUNT_JSON",
    fallback_env_vars: tuple = ("GDRIVE_SERVICE_ACCOUNT_JSON", "GOOGLE_SERVICE_ACCOUNT_JSON"),
) -> str:
    """Récupère la clé JSON Google Cloud dédiée aux traductions Ads (avec repli si configuré)."""
    for var_name in (primary_env_var, *fallback_env_vars):
        val = os.getenv(var_name)
        if val and val.strip():
            return val.strip()
    raise ValueError(
        f"Aucune clé Google Cloud trouvée dans les variables d'environnement "
        f"({primary_env_var}, {', '.join(fallback_env_vars)})."
    )


def download_csv_from_gdrive(
    target_filename: str = "url_map.csv",
    folder_id: str = DEFAULT_URL_MAP_FOLDER_ID,
    service_account_json_str: str | None = None,
) -> str | None:
    """
    Télécharge le contenu texte d'un CSV existant dans le dossier Google Drive cible.
    Retourne None si le fichier est absent ou vide.
    """
    raw_json = service_account_json_str or resolve_ads_service_account_json()
    target_folder = folder_id or os.getenv("URL_MAP_DRIVE_FOLDER_ID") or DEFAULT_URL_MAP_FOLDER_ID
    service = _build_drive_service(raw_json)

    safe_filename = os.path.basename(target_filename).replace("'", "\\'")
    query = f"'{target_folder}' in parents and name = '{safe_filename}' and trashed = false"

    results = (
        service.files()
        .list(
            q=query,
            pageSize=1,
            fields="files(id, name)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
    )
    items = results.get("files", [])
    if not items:
        return None

    file_id = items[0]["id"]
    request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()

    raw_bytes = buf.getvalue()
    if not raw_bytes:
        return ""
    return raw_bytes.decode("utf-8-sig")


def upload_feed_to_gdrive(file_path, folder_id, service_account_json_str):
    """
    Téléverse ou remplace le fichier XML dans le dossier Google Drive spécifié.
    Résout les erreurs de quota des Comptes de Service.
    """
    service = _build_drive_service(service_account_json_str)

    filename = os.path.basename(file_path)
    safe_filename = filename.replace("'", "\\'")

    query = f"'{folder_id}' in parents and name = '{safe_filename}' and trashed = false"
    results = (
        service.files()
        .list(
            q=query,
            pageSize=1,
            fields="files(id)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
    )
    items = results.get("files", [])

    media = MediaFileUpload(file_path, mimetype="application/xml", resumable=True)

    if items:
        file_id = items[0]["id"]
        updated_file = (
            service.files()
            .update(
                fileId=file_id,
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            )
            .execute()
        )
        print(f"Fichier Google Drive mis à jour avec succès (ID: {updated_file.get('id')})")
    else:
        raise Exception(
            f"Le fichier '{filename}' n'existe pas encore dans le dossier Google Drive.\n"
            "Pour éviter les erreurs de quota du Compte de Service, veuillez créer/téléverser un fichier vide nommé "
            f"'{filename}' directement dans votre dossier Google Drive, puis relancez le workflow."
        )


def upload_csv_to_gdrive(
    csv_content: str,
    target_filename: str = "url_map.csv",
    folder_id: str = DEFAULT_URL_MAP_FOLDER_ID,
    service_account_json_str: str | None = None,
    create_if_missing: bool = False,
):
    """
    Met à jour un fichier CSV existant dans le dossier Google Drive cible ("KGI - URL Map")
    en utilisant la clé du projet Google Ads (ou une clé fournie explicitement).
    """
    raw_json = service_account_json_str or resolve_ads_service_account_json()
    target_folder = folder_id or os.getenv("URL_MAP_DRIVE_FOLDER_ID") or DEFAULT_URL_MAP_FOLDER_ID
    service = _build_drive_service(raw_json)

    safe_filename = os.path.basename(target_filename).replace("'", "\\'")
    query = f"'{target_folder}' in parents and name = '{safe_filename}' and trashed = false"

    results = (
        service.files()
        .list(
            q=query,
            pageSize=1,
            fields="files(id, name)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
    )
    items = results.get("files", [])

    payload_bytes = csv_content.encode("utf-8-sig")
    media = MediaIoBaseUpload(io.BytesIO(payload_bytes), mimetype="text/csv", resumable=True)

    if items:
        file_id = items[0]["id"]
        updated_file = (
            service.files()
            .update(
                fileId=file_id,
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            )
            .execute()
        )
        print(f"CSV '{safe_filename}' mis à jour sur Drive (ID: {updated_file.get('id')})")
    elif create_if_missing:
        file_metadata = {
            "name": safe_filename,
            "parents": [target_folder],
        }
        created_file = (
            service.files()
            .create(
                body=file_metadata,
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            )
            .execute()
        )
        print(f"CSV '{safe_filename}' créé sur Drive (ID: {created_file.get('id')})")
    else:
        raise Exception(
            f"Le fichier '{safe_filename}' n'existe pas encore dans le dossier 'KGI - URL Map' ('{target_folder}').\n"
            "Pour éviter les erreurs de quota du Compte de Service, veuillez créer/téléverser un fichier nommé "
            f"'{safe_filename}' directement dans le dossier 'KGI - URL Map' sur Google Drive, puis relancez le workflow."
        )
