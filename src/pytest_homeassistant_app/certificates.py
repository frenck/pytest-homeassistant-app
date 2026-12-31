"""Create a certificate for apps that use SSL."""

from __future__ import annotations

from typing import TYPE_CHECKING

import trustme

if TYPE_CHECKING:
    from pathlib import Path


def create_certificate(folder: Path, host: str) -> Path:
    """Create a certificate for a host in a folder, and return its authority.

    The files have the names that Home Assistant uses in `/ssl`. Clients have to trust the
    authority, as nobody else knows it.
    """
    authority = trustme.CA()
    certificate = authority.issue_cert(*{host, "localhost"})
    certificate.private_key_pem.write_to_path(folder / "privkey.pem")
    for blob in certificate.cert_chain_pems:
        blob.write_to_path(folder / "fullchain.pem", append=True)
    authority.cert_pem.write_to_path(folder / "ca.pem")
    return folder / "ca.pem"
