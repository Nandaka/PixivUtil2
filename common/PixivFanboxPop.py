# -*- coding: utf-8 -*-
import base64
import json
import threading
from contextlib import contextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit

from bs4 import BeautifulSoup
from Cryptodome.Hash import SHA256
from Cryptodome.PublicKey import ECC
from Cryptodome.Signature import DSS

import common.PixivHelper as PixivHelper
from common.PixivException import PixivException

_key_lock = threading.Lock()
_challenge_lock = threading.Lock()


def _base64url_encode(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def ensure_key(config):
    with _key_lock:
        if config.fanboxPopJwk:
            return

        def encode_coordinate(value):
            return _base64url_encode(int(value).to_bytes(32, "big"))

        key = ECC.generate(curve="P-256")
        jwk = {
            "kty": "EC",
            "crv": "P-256",
            "x": encode_coordinate(key.pointQ.x),
            "y": encode_coordinate(key.pointQ.y),
            "d": encode_coordinate(key.d),
        }
        config.fanboxPopJwk = json.dumps(jwk, separators=(",", ":"))
        try:
            config.writeConfig(path=config.configFileLocation)
        except Exception:
            config.fanboxPopJwk = ""
            raise


def extract_csrf_token(html):
    page = BeautifulSoup(html, "html.parser")
    metadata = page.find("meta", id="metadata", attrs={"name": "metadata"})
    if metadata is not None:
        try:
            csrf_token = json.loads(metadata["content"])["csrfToken"]
        except (KeyError, TypeError, ValueError):
            pass
        else:
            if isinstance(csrf_token, str) and csrf_token.strip():
                return csrf_token

    raise PixivException("FANBOX page does not contain a valid CSRF token.",
                         errorCode=PixivException.CANNOT_LOGIN)


def _fetch_csrf_token(url, *, request, return_to):
    try:
        if not isinstance(url, str) or any(ord(char) <= 32 or ord(char) == 127 for char in url):
            raise ValueError
        target = urlsplit(url)
        if (target.scheme, target.netloc, target.path) != ("https", "www.fanbox.cc", "/pop"):
            raise ValueError
        if not target.query or "#" in url:
            raise ValueError
    except ValueError:
        raise PixivException("FANBOX returned an invalid PoP redirect URL.",
                             errorCode=PixivException.CANNOT_LOGIN) from None

    query = parse_qsl(target.query, keep_blank_values=True)
    for i, (name, _) in enumerate(query):
        if name == "return_to":
            query[i] = (name, return_to)
            break
    else:
        query.append(("return_to", return_to))
    pop_url = target._replace(query=urlencode(query)).geturl()

    def redact_metadata(body):
        page = BeautifulSoup(body, "html.parser")
        for metadata in page.find_all("meta", id="metadata", attrs={"name": "metadata"}):
            metadata["content"] = "<redacted>"
        return str(page)

    with request("GET", pop_url, headers={"Accept": "text/html"}, response_for_trace=redact_metadata) as response:
        if response.status_code != 200:
            raise PixivException(f"FANBOX PoP page failed (HTTP {response.status_code}).",
                                 errorCode=PixivException.CANNOT_LOGIN)
        return extract_csrf_token(response.text)


def _complete_challenge(config, request, register_key, return_to, csrf_token):
    if register_key:
        ensure_key(config)

    jwk = json.loads(config.fanboxPopJwk)
    private_value = int.from_bytes(base64.urlsafe_b64decode(jwk["d"] + "="), "big")
    private_key = ECC.construct(curve="P-256", d=private_value)
    signer = DSS.new(private_key, "fips-186-3", encoding="binary")
    csrf_headers = {"x-csrf-token": csrf_token}

    with _challenge_lock:
        with request("POST", "/pop.createChallenge", headers=csrf_headers) as response:
            if response.status_code != 200:
                raise PixivException(f"FANBOX pop.createChallenge failed (HTTP {response.status_code}).",
                                     errorCode=PixivException.CANNOT_LOGIN)
            challenge = response.json()["body"]["challenge"]

        challenge_hash = SHA256.new(challenge.encode("ascii"))
        signature = signer.sign(challenge_hash)
        payload = {
            "signature": _base64url_encode(signature),
            "returnTo": return_to,
        }
        endpoint = "/pop.verifySignature"
        if register_key:
            endpoint = "/pop.registerKey"
            payload["publicKey"] = {
                "crv": "P-256",
                "ext": True,
                "key_ops": ["verify"],
                "kty": "EC",
                "x": jwk["x"],
                "y": jwk["y"],
            }

        with request("POST", endpoint, payload, headers=csrf_headers) as response:
            if response.status_code != 200:
                raise PixivException(f"FANBOX {endpoint[1:]} failed (HTTP {response.status_code}).",
                                     errorCode=PixivException.CANNOT_LOGIN)


@contextmanager
def get_with_retry(config, request, endpoint, return_to):
    attempted = set()
    csrf_token = None
    while True:
        with request("GET", endpoint) as response:
            denied = None
            if response.status_code == 403:
                try:
                    denied = response.json()
                except ValueError:
                    pass
            error = denied.get("error") if isinstance(denied, dict) else None
            if error not in ("pop_key_registration_required", "pop_signature_required"):
                yield response
                return
            if error in attempted:
                raise PixivException(f"FANBOX still requires PoP after retry: {error}.",
                                     errorCode=PixivException.CANNOT_LOGIN)

        attempted.add(error)
        register_key = error == "pop_key_registration_required"
        if not register_key and not config.fanboxPopJwk:
            raise PixivException("FANBOX requires a PoP signature but no local key is configured.",
                                 errorCode=PixivException.CANNOT_LOGIN)
        if csrf_token is None:
            body = denied.get("body")
            redirect_to = body.get("redirectTo") if isinstance(body, dict) else None
            csrf_token = _fetch_csrf_token(redirect_to, request=request, return_to=return_to)

        PixivHelper.get_logger().debug("FANBOX handling %s before retrying %s.", error, endpoint)
        _complete_challenge(config, request, register_key, return_to, csrf_token)
