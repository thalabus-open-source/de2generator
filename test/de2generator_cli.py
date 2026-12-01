"""Command-line client for de2generator."""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import httpx

CONFIG_PATH = Path(__file__).resolve().with_name("config.json")
SYSTEM_PROMPT_PATH = Path(__file__).resolve().with_name("system_prompt.txt")
TOKEN_REFERENCE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")


def build_parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(
        prog="de2generator",
        description="Command-line client for de2generator.",
    )


def read_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.is_file():
        for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#"):
                key, separator, value = line.removeprefix("export ").partition("=")
                if separator:
                    values[key.strip()] = value.strip().strip("\"'")
    return values


def resolve_token(token: str, dotenv_path: Path | None = None) -> str:
    resolved_token = token
    match = TOKEN_REFERENCE.fullmatch(token)
    if match is not None:
        variable_name = match.group(1)
        env_path = dotenv_path if dotenv_path is not None else Path.cwd() / ".env"
        if variable_name in os.environ:
            resolved_token = os.environ[variable_name]
        else:
            dotenv_values = read_dotenv(env_path)
            if variable_name in dotenv_values:
                resolved_token = dotenv_values[variable_name]
            else:
                raise ValueError(
                    f"{variable_name} is not set in the OS environment or {env_path}"
                )
    return resolved_token


def load_config(
    config_path: Path = CONFIG_PATH,
    dotenv_path: Path | None = None,
) -> dict[str, str]:
    raw_config = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw_config, dict):
        raise ValueError("config.json must contain a JSON object")

    config: dict[str, str] = {}
    for field in ("llm_endpoint", "token", "model"):
        value = raw_config.get(field)
        if not isinstance(value, str):
            raise ValueError(f"config field {field!r} must be a string")
        config[field] = value

    proxy_config = raw_config.get("de2generator")
    if not isinstance(proxy_config, dict):
        raise ValueError("config field 'de2generator' must be an object")
    proxy_endpoint = proxy_config.get("endpoint")
    if not isinstance(proxy_endpoint, str):
        raise ValueError("config field 'de2generator.endpoint' must be a string")
    config["de2generator_endpoint"] = proxy_endpoint
    config["token"] = resolve_token(config["token"], dotenv_path)
    return config


def load_system_prompt(path: Path = SYSTEM_PROMPT_PATH) -> str:
    system_prompt = path.read_text(encoding="utf-8").strip()
    if not system_prompt:
        raise ValueError("system_prompt.txt must not be empty")
    return system_prompt


def request_completion(
    proxy_endpoint: str,
    model_endpoint: str,
    token: str,
    model: str,
    system_prompt: str,
    prompt: str,
) -> tuple[int, str]:
    exit_code = 0
    answer = ""
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 2048,
        "de2generator": {
            "model_endpoint": model_endpoint,
            "agent_name": "test-cli",
        },
    }
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{proxy_endpoint.rstrip('/')}/v1/chat/completions"

    try:
        with httpx.Client(timeout=120.0, trust_env=False) as client:
            response = client.post(url, json=payload, headers=headers)
    except httpx.RequestError as error:
        print(f"de2generator is unreachable ({type(error).__name__})", file=sys.stderr)
        exit_code = 2
    else:
        if response.status_code != 200:
            print(f"de2generator returned HTTP {response.status_code}", file=sys.stderr)
            exit_code = 3
        else:
            try:
                data = response.json()
                answer = str(data["choices"][0]["message"].get("content") or "").strip()
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                print("Invalid response from de2generator", file=sys.stderr)
                exit_code = 3
            if exit_code == 0 and not answer:
                print("de2generator returned an empty response", file=sys.stderr)
                exit_code = 4
    return exit_code, answer


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    parser.add_argument("prompt", nargs="+", help="Prompt for the configured model")
    parser.add_argument("--model", default="", help="Override the configured model")
    args = parser.parse_args(argv)
    exit_code = 0

    if not args.prompt:
        parser.print_help()
    else:
        try:
            config = load_config()
            system_prompt = load_system_prompt()
        except (OSError, ValueError) as error:
            print(f"Configuration error: {error}", file=sys.stderr)
            exit_code = 1
        else:
            model = args.model.strip() or config["model"]
            if not model:
                print("Configuration error: model name is missing", file=sys.stderr)
                exit_code = 1
            elif not config["token"]:
                print("Configuration error: token is missing", file=sys.stderr)
                exit_code = 1
            else:
                exit_code, answer = request_completion(
                    config["de2generator_endpoint"],
                    config["llm_endpoint"],
                    config["token"],
                    model,
                    system_prompt,
                    " ".join(args.prompt),
                )
                if exit_code == 0:
                    print(answer)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())