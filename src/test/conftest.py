"""Test setup: the tests never read the developer's .env (utils.envfile, DE2_DOTENV=0)."""

import os

os.environ["DE2_DOTENV"] = "0"
