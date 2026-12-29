"""Prüfung von TLS-Zertifikaten für Mail, Teams und API-Schritte."""

import ssl


def tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    # Firmeneigene Zertifizierungsstellen erfüllen die strenge Formprüfung ab Python 3.13 oft nicht.
    # Kette und Hostname werden weiter geprüft.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context
