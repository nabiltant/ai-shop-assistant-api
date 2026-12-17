import os

# Tests never read the developer's real .env
os.environ["APP_ENV_FILE"] = ""
