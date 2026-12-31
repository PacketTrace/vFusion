"""Generate the broker's TLS material and credentials in-process.

This existed as a shell script the operator had to run on the docker host
before touching the UI, which is a strange thing to ask of a product whose
entire point is that configuring MQTT should not require knowing MQTT.
The camera's certificate requirements are the fiddliest part of the whole
setup and the least reasonable to make someone hand-assemble:

* the CA needs ``basicConstraints=CA:TRUE`` -- openssl's ``req -x509``
  omits it under LibreSSL, which the camera reports as "bad certificate"
* the leaf needs ``extendedKeyUsage=serverAuth``
* the leaf's SAN must contain the exact address in ``broker_host_port``,
  which is why changing the broker address invalidates every camera

Getting any of them wrong produces a TLS error in a container log the
operator has no reason to be reading.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import hmac
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


logger = logging.getLogger(__name__)

# ./mqtt on the host, mounted read-write. Certs land in certs/, the broker
# password file next to them, and both containers read from the same place.
MQTT_DIR = Path(os.environ.get("MQTT_DIR", "/app/mqtt-host"))
CERT_DIR = MQTT_DIR / "certs"
PASSWD_PATH = MQTT_DIR / "passwd"
CREDS_PATH = MQTT_DIR / "credentials.enc"
# Not a secret, and needed by the UI to prefill the camera form.
HOST_PATH = MQTT_DIR / "broker-host.txt"
CA_PATH = CERT_DIR / "root_ca.pem"
# Who may do what on the broker. Generated, like the password file.
ACL_PATH = MQTT_DIR / "acl"

# The one topic cameras publish to, and so the one a reader may read.
TRACKS_TOPIC = "/occupancy_trend/tracks"

# Other things on the operator's network that may read the stream:
#   MQTT_READERS=name:password[,name:password...]
# Set in .env rather than through the UI because the consumer needs the
# same password in *its* configuration, so the operator already has to
# hold it somewhere; generating it here and showing it once would only
# add a copy step.
READERS_ENV = "MQTT_READERS"
_READER_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

CERT_YEARS = 10

# Mosquitto's password format is
#   <user>:$7$<iterations>$<salt-b64>$<hash-b64>
# PBKDF2-HMAC-SHA512, 64-byte derived key. The iteration count is read back
# out of the file, so this value only has to be consistent with itself.
PBKDF2_ITERATIONS = 101
SALT_BYTES = 12


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def generate_certs(broker_host: str) -> dict[str, str]:
    """Create a CA and a server cert valid for ``broker_host``.

    Returns a summary; the CA text is what gets pushed to cameras.
    """
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    not_after = now + timedelta(days=365 * CERT_YEARS)

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "vFusion-MQTT-RootCA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False, content_commitment=False,
                key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=True, crl_sign=True,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )

    san = (
        x509.IPAddress(ipaddress.ip_address(broker_host))
        if _is_ip(broker_host)
        else x509.DNSName(broker_host)
    )
    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, broker_host)]))
        .issuer_name(ca_name)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([san]), critical=False)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = ca_cert.public_bytes(serialization.Encoding.PEM).decode()
    srv_pem = srv_cert.public_bytes(serialization.Encoding.PEM).decode()
    srv_key_pem = srv_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()

    CA_PATH.write_text(ca_pem)
    (CERT_DIR / "server.pem").write_text(srv_pem)
    # Leaf first, then the CA: nginx serves the chain, and a camera handed
    # only the leaf reports "unknown ca".
    (CERT_DIR / "fullchain.pem").write_text(srv_pem + ca_pem)
    key_path = CERT_DIR / "server.key"
    key_path.write_text(srv_key_pem)
    os.chmod(key_path, 0o600)

    try:
        HOST_PATH.write_text(broker_host)
    except OSError as e:
        logger.warning("could not record broker host: %s", e)

    logger.info("generated broker certs for %s", broker_host)
    return {
        "broker_host": broker_host,
        "san": ("IP:" if _is_ip(broker_host) else "DNS:") + broker_host,
        "expires": not_after.date().isoformat(),
        "ca_pem": ca_pem,
    }


def mosquitto_hash(password: str) -> str:
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, PBKDF2_ITERATIONS, 64)
    return (
        f"$7${PBKDF2_ITERATIONS}$"
        f"{base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"
    )


def _hash_matches(password: str, hashed: str) -> bool:
    """Whether a line from the password file is this password's hash."""
    parts = hashed.split("$")
    if len(parts) != 5 or parts[0] != "" or parts[1] != "7":
        return False
    try:
        iterations = int(parts[2])
        salt = base64.b64decode(parts[3])
        want = base64.b64decode(parts[4])
    except ValueError:
        return False
    if iterations < 1:
        return False
    got = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, iterations, len(want) or 64)
    return hmac.compare_digest(got, want)


def readers() -> dict[str, str]:
    """Reader accounts from MQTT_READERS, as {name: password}.

    Malformed entries are skipped with a warning rather than raised: this
    runs at startup, and a typo in an optional setting must not stop the
    app from booting.
    """
    out: dict[str, str] = {}
    for entry in re.split(r"[,\s]+", os.environ.get(READERS_ENV, "").strip()):
        if not entry:
            continue
        name, sep, password = entry.partition(":")
        if not sep or not password or not _READER_NAME.match(name):
            logger.warning(
                "%s: ignoring an entry that is not name:password (name: letters, digits, . _ -)",
                READERS_ENV,
            )
            continue
        out[name] = password
    return out


def _write_public(path: Path, text: str) -> bool:
    """Write a file mosquitto has to read. Returns whether it changed.

    0644, not 0600. These files are written by the backend (root) and read
    by mosquitto, which drops to uid 1883 -- a root-owned 0600 file is
    unreadable to it, so the broker exits at startup, and a container
    that exited has no DNS entry, so the failure surfaces as the broker
    hostname "not resolving". The password file holds PBKDF2-SHA512 hashes
    rather than secrets; mosquitto's own objection is to world-*writable*
    files.
    """
    try:
        if path.read_text() == text:
            return False
    except (FileNotFoundError, IsADirectoryError):
        pass
    MQTT_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.chmod(path, 0o644)
    return True


def sync_broker_files() -> dict[str, object]:
    """Bring the broker's password file and access list in step with what
    is configured: the camera account from setup, plus any readers.

    Safe to call at every boot and under a running broker. Mosquitto reads
    both files only at startup, so the one thing that must never happen is
    a line changing for an account whose password did not: an existing
    hash that still matches its password is kept byte for byte, and a file
    that would come out identical is not rewritten at all. A changed file
    takes effect at the broker's next restart; the return value says
    whether one is needed.

    The access list is what makes a reader a reader. Without it every
    account on the broker could publish to the tracks topic, and anything
    consuming the stream would believe boxes that no camera sent.
    """
    creds = load_credentials()
    extra = readers()
    if creds and creds["username"] in extra:
        logger.warning(
            "%s: %r is the camera account's own name; that reader is ignored",
            READERS_ENV, creds["username"],
        )
        del extra[creds["username"]]

    passwd_changed = False
    # No camera account yet means setup has not run. Leave the password
    # file alone: the broker cannot start without one, which is correct --
    # there is nothing for it to serve.
    if creds:
        current: dict[str, str] = {}
        try:
            for line in PASSWD_PATH.read_text().splitlines():
                user, sep, hashed = line.partition(":")
                if sep:
                    current[user] = hashed
        except (FileNotFoundError, IsADirectoryError):
            pass
        wanted = {creds["username"]: creds["password"], **extra}
        lines = []
        for user, password in wanted.items():
            kept = current.get(user, "")
            lines.append(
                f"{user}:{kept if _hash_matches(password, kept) else mosquitto_hash(password)}"
            )
        passwd_changed = _write_public(PASSWD_PATH, "\n".join(lines) + "\n")

    acl = [
        "# Written by vFusion. Edits are overwritten at the next start.",
        "# Accounts not listed here can log in but can do nothing.",
    ]
    if creds:
        acl += ["", "# Cameras, and vFusion's own subscriber.", f"user {creds['username']}", "topic readwrite #"]
    for name in extra:
        acl += ["", f"# Reader ({READERS_ENV}).", f"user {name}", f"topic read {TRACKS_TOPIC}"]
    acl_changed = _write_public(ACL_PATH, "\n".join(acl) + "\n")

    if passwd_changed or acl_changed:
        logger.info(
            "broker accounts changed (readers: %s); restart mqtt-broker for it to take effect",
            ", ".join(extra) or "none",
        )
    return {
        "readers": sorted(extra),
        "restart_needed": passwd_changed or acl_changed,
    }


def save_credentials(username: str, password: str) -> None:
    """Keep the broker credentials so nothing has to be retyped.

    Mosquitto only ever stores a hash, but two other things need the
    plaintext: the ingest subscriber, and the config we push to cameras.
    Showing it once and asking the operator to paste it into .env made a
    generated secret their problem to carry, and losing the tab lost the
    broker. Encrypted with the same Fernet key as connection secrets, so
    it is no more exposed than a Verkada API key already is.
    """
    from app.crypto import encrypt_secret

    MQTT_DIR.mkdir(parents=True, exist_ok=True)
    CREDS_PATH.write_text(
        encrypt_secret({"username": username, "password": password})
    )
    os.chmod(CREDS_PATH, 0o600)


def load_credentials() -> dict[str, str] | None:
    """Stored broker credentials, or None if setup has not been run."""
    from app.crypto import decrypt_secret

    try:
        data = decrypt_secret(CREDS_PATH.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning("could not read stored broker credentials: %s", e)
        return None
    if not isinstance(data, dict):
        return None
    username = data.get("username")
    password = data.get("password")
    if not username or not password:
        return None
    return {"username": str(username), "password": str(password)}


def clear() -> list[str]:
    """Remove all generated broker material. Returns what was deleted."""
    removed: list[str] = []
    for path in (CREDS_PATH, PASSWD_PATH, CA_PATH, HOST_PATH,
                 CERT_DIR / "server.pem", CERT_DIR / "server.key",
                 CERT_DIR / "fullchain.pem"):
        try:
            path.unlink()
            removed.append(path.name)
        except FileNotFoundError:
            continue
        except OSError as e:
            logger.warning("could not remove %s: %s", path, e)
    return removed


def generate_password(length: int = 24) -> str:
    return secrets.token_urlsafe(length)


def broker_host() -> str | None:
    """The address the certificate was generated for.

    Cameras must be pointed at exactly this — it is in the certificate's
    SAN, so a different address that still routes will fail the
    handshake. Knowing it means the UI can fill the field in rather than
    asking someone to remember it per camera.

    Reads the note written at generation time, and falls back to the
    certificate itself when that note is missing. The fallback matters:
    a deployment that generated certs before the note existed would
    otherwise have to regenerate — and regenerating means re-pushing
    every camera — to get back something the certificate already says.
    """
    try:
        host = HOST_PATH.read_text().strip()
        if host:
            return host
    except OSError:
        pass
    return _host_from_cert()


def _host_from_cert() -> str | None:
    """Pull the SAN back out of the server certificate."""
    try:
        pem = (CERT_DIR / "server.pem").read_bytes()
    except OSError:
        return None
    try:
        cert = x509.load_pem_x509_certificate(pem)
        san = cert.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value
    except Exception as e:  # noqa: BLE001 — a malformed cert is not fatal here
        logger.warning("could not read SAN from server cert: %s", e)
        return None

    for entry in san.get_values_for_type(x509.DNSName):
        return str(entry)
    for entry in san.get_values_for_type(x509.IPAddress):
        return str(entry)
    return None


def state() -> dict[str, object]:
    creds = load_credentials()
    return {
        "ca_present": CA_PATH.is_file(),
        "passwd_present": PASSWD_PATH.is_file(),
        "credentials_present": creds is not None,
        "broker_host": broker_host(),
        "username": creds["username"] if creds else None,
        "readers": sorted(readers()),
        "cert_dir": str(CERT_DIR),
    }
