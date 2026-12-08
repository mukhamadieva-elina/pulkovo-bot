import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv
from .storage import validate_database_url

ROOT = Path(__file__).resolve().parent.parent


def secret(name):
    filename = os.getenv(name + '_FILE', '').strip()
    if not filename:
        return os.getenv(name, '')
    path = Path(filename)
    return (path if path.is_absolute() else ROOT / path).read_text().strip()


@dataclass(frozen=True)
class Config:
    database_url: str
    vk_token: str = ""
    group_id: int = 0
    gigachat_key: str = ""
    gigachat_scope: str = "GIGACHAT_API_PERS"
    gigachat_model: str = "GigaChat-2-Pro"
    ca_file: str | bool = True
    external_user_data: bool = False
    admin_password: str = ""
    secret_key: str = ""
    admin_https_only: bool = False
    data_directory: Path = ROOT / 'data'

    def __post_init__(self):
        validate_database_url(self.database_url)

    @property
    def data_dir(self):
        return self.data_directory

    @classmethod
    def load(cls):
        load_dotenv(ROOT / ".env")
        database_url = secret('DATABASE_URL').strip()
        validate_database_url(database_url)
        # libpq reads PGPASSWORD itself. Compose mounts the password separately from the URL.
        if os.getenv('PGPASSWORD_FILE'):
            os.environ['PGPASSWORD'] = secret('PGPASSWORD')
        data_dir = Path(os.getenv('APP_DATA_DIR', 'data'))
        ca = os.getenv("GIGACHAT_CA_BUNDLE_FILE", "").strip()
        if not ca and (ROOT / ".certs/gigachat.pem").exists():
            ca = str(ROOT / ".certs/gigachat.pem")
        if ca and not Path(ca).is_absolute():
            ca = str(ROOT / ca)
        return cls(
            database_url=database_url,
            vk_token=secret("VK_TOKEN"),
            group_id=int(os.getenv("VK_GROUP_ID", "0") or 0),
            gigachat_key=secret("GIGACHAT_AUTH_TOKEN"),
            gigachat_scope=os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS"),
            gigachat_model=os.getenv("GIGACHAT_MODEL", "GigaChat-2-Pro"),
            ca_file=ca or True,
            external_user_data=os.getenv("ALLOW_EXTERNAL_USER_DATA", "false").lower() == "true",
            admin_password=secret("ADMIN_PASSWORD"),
            secret_key=secret("ADMIN_SECRET_KEY"),
            admin_https_only=os.getenv("ADMIN_HTTPS_ONLY", "false").lower()=="true",
            data_directory=data_dir if data_dir.is_absolute() else ROOT / data_dir,
        )
