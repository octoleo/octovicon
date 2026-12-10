"""Authenticate the GX TLS peer before HTTPS or MQTT can send application data."""
import fcntl
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import sys
import tempfile


LOCAL_NETS = tuple(ipaddress.ip_network(network) for network in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
    "169.254.0.0/16", "fc00::/7", "fe80::/10", "::1/128",
))


def local_address(address):
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in network for network in LOCAL_NETS)


def require_local(host):
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses or not all(local_address(info[4][0]) for info in addresses):
        raise ValueError(f"{host} must resolve exclusively to private, loopback or link-local addresses; use CA verification")


def local_context(host, context, pin=None):
    """Both urllib and Paho use this socket, including Paho's deferred handshake."""
    warn_on_failure = False

    class LocalSocket(ssl.SSLSocket):
        def do_handshake(self, *args, **kwargs):
            nonlocal warn_on_failure
            try:
                if not local_address(self.getpeername()[0]):
                    raise ssl.SSLCertVerificationError("Refusing non-local GX peer")
                super().do_handshake(*args, **kwargs)
                if pin and digest(self.getpeercert(binary_form=True)) != pin:
                    raise ssl.SSLCertVerificationError(f"Certificate fingerprint changed for {host}")
                warn_on_failure = bool(pin)
            except OSError as exc:
                self.close()
                if warn_on_failure and isinstance(exc, ssl.SSLCertVerificationError):
                    # Paho silently retries this error on background reconnects.
                    warn_on_failure = False
                    print(f"Warning: TLS certificate verification failed for {host}: {exc}. "
                          "Check the GX certificate before reconnecting.", file=sys.stderr, flush=True)
                raise

    context.octovicon_pin = pin
    context.sslsocket_class = LocalSocket
    return context


def unverified_context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def probe(host, context):
    """TLS only. No HTTP request, cookie or password is sent."""
    with socket.create_connection((host, 443), timeout=10) as sock:
        with context.wrap_socket(sock, server_hostname=host) as peer:
            return peer.getpeercert(binary_form=True)


def digest(certificate):
    return hashlib.sha256(certificate).hexdigest()


def display(pin):
    return ":".join(pin[i:i + 2].upper() for i in range(0, len(pin), 2))


def pin_path(directory, host):
    name = host.rstrip(".").lower()
    # Hostnames can be longer than NAME_MAX after adding the file extension.
    if len(name.encode()) > 245:
        name = "sha256-" + hashlib.sha256(name.encode()).hexdigest()
    return directory / (name + ".sha256")


def safe_directory(directory):
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError(f"Unsafe trust directory (must be owned by you and not writable by others): {directory}")


def read_pin(path):
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "r", encoding="ascii") as record:
            info = os.fstat(record.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022):
                raise ValueError(f"Unsafe certificate record: {path}")
            value = record.read(67).strip()
            if not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError(f"Invalid certificate record: {path}")
            return value
    except FileNotFoundError:
        return None


def save_pin(path, old, new):
    directory = path.parent
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    safe_directory(directory.parent)
    directory.mkdir(mode=0o700, exist_ok=True)
    safe_directory(directory)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if read_pin(path) != old:
            raise ValueError("The saved certificate changed during approval. Run octovicon again.")
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as tmp:
            try:
                tmp.write(new + "\n")
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    finally:
        os.close(fd)


def prepare_tls(host, directory, ca_file=None, insecure=False, replace=False, *, has_session=False):
    """Return the context for both protocols and whether the identity was replaced."""
    path = pin_path(directory, host)
    for parent in (directory.parent, directory):
        if parent.exists() or parent.is_symlink():
            safe_directory(parent)
    old = read_pin(path)
    interactive = sys.stdin.isatty()
    if replace and (not interactive or not old or ca_file):
        raise ValueError("--trust-new-certificate requires a terminal and an existing local pin; omit --ca-file")
    if insecure and not old:
        print("Warning: GX TLS certificate verification is disabled", file=sys.stderr)
        return unverified_context(), False

    standard = ssl.create_default_context(cafile=ca_file)
    if not old:
        # A fresh unattended install needs a terminal login regardless of TLS.
        if not interactive and not has_session:
            return standard, False
        try:
            probe(host, standard)
            return standard, False
        except ssl.SSLCertVerificationError as exc:
            # OpenSSL X509_V_ERR_DEPTH_ZERO_SELF_SIGNED_CERT. Other validation
            # failures (including a wrong explicit CA) never trigger enrollment.
            if ca_file or exc.verify_code != 18:
                raise
            require_local(host)
            if not interactive:
                raise ValueError(f"GX certificate is untrusted. Run octovicon run in a terminal to verify {host}.") from exc

    require_local(host)
    cert = probe(host, local_context(host, unverified_context()))
    current = digest(cert)
    if old and current != old and not replace:
        raise ValueError(f"Certificate fingerprint changed for {host}. Verify the new fingerprint independently, then run octovicon run --trust-new-certificate.")
    if ca_file:
        # Existing pins are an additional condition even with an explicit CA.
        context = standard
    else:
        # Verify dates and proof of possession with OpenSSL. The local alias
        # need not be listed in the device-generated certificate's SAN.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(cert))
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context = local_context(host, context, current)
    probe(host, context)  # Validate the candidate before offering or recording it.
    if current != old:
        if old:
            print(f"Saved SHA-256: {display(old)}", file=sys.stderr)
        print(f"GX certificate for {host}\nSHA-256: {display(current)}\n"
              "Compare this fingerprint with the GX certificate through a trusted channel.", file=sys.stderr)
        print("Trust this certificate? Type yes to accept: ", end="", file=sys.stderr, flush=True)
        if sys.stdin.readline().strip() != "yes":
            raise ValueError("Certificate was not trusted; no login was sent")
        save_pin(path, old, current)
    return context, bool(old and old != current)
