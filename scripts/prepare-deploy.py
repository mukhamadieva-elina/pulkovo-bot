"""Create local deployment secret files without printing or overwriting their contents."""
import secrets
from pathlib import Path

root = Path(__file__).resolve().parents[1]
folder = root/'deploy/secrets'
folder.mkdir(parents=True, exist_ok=True, mode=0o700)
folder.chmod(0o700)
(root/'deploy/certs').mkdir(parents=True, exist_ok=True)
for name in ('postgres_password','database_password','admin_password','admin_secret_key','vk_token','gigachat_auth_token'):
    path = folder/name
    if not path.exists():
        value = '' if name in ('vk_token','gigachat_auth_token') else secrets.token_urlsafe(36)
        path.write_text(value)
        # Parent directory is 0700 on the host. Readable mount for the nonroot app user.
        path.chmod(0o444)
config = root/'.env.docker'
if not config.exists():
    config.write_text((root/'.env.docker.example').read_text())
    config.chmod(0o600)
print('Deployment files prepared. Set VK_GROUP_ID in .env.docker and fill deploy/secrets/vk_token and gigachat_auth_token. Existing files were not overwritten.')
