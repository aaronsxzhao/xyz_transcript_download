"""Password strength and anonymous compromised-password range checks."""
import hmac
from pwnedpasswords import Password
import httpx
from fastapi import HTTPException


def validate_new_password(password: str):
    if len(password) < 8 or len(password) > 1024:
        raise HTTPException(status_code=400, detail='Choose a password with 8–1024 characters.')
    # HIBP range identifiers are protocol-specific, never password verifiers.
    # Force plaintext input even for a 40-hex-character password. Use only the
    # local encoding step; keep the padded, prefix-only HTTP request here.
    identifier = Password(password, plain_text=True).value.upper()
    prefix, expected = identifier[:5], identifier[5:]
    try:
        response = httpx.get('https://api.pwnedpasswords.com/range/' + prefix,
                             headers={'Add-Padding': 'true'}, timeout=5)
        response.raise_for_status()
        valid = False
        for line in response.text.splitlines():
            suffix, _, count = line.partition(':')
            if (len(suffix) != len(expected) or not suffix.isascii() or not count.strip().isdecimal()
                    or any(c not in '0123456789ABCDEF' for c in suffix.upper())):
                raise ValueError('Invalid password range response')
            if int(count) > 0:
                valid = True
                if hmac.compare_digest(suffix.upper(), expected):
                    raise HTTPException(status_code=400, detail='This password appears in known data breaches. Choose a different password.')
        if not valid:
            raise ValueError('Empty password range response')
    except (httpx.HTTPError, ValueError):
        raise HTTPException(status_code=503, detail='Password safety check is temporarily unavailable. Please retry.')
