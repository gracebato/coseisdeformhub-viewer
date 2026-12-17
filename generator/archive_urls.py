"""Where the viewer finds the COSEIS archive: the one place for its public address.

Products are listed in the catalogs by their aria-share URL. A local copy of the archive (--mirror /
--archive / --local-root) must have the same layout below its root as COSEIS-ONE_STOP_SHOP/ has on
aria-share, so a product's local path is its URL with ARCHIVE_URL_ROOT replaced by that root.
"""

ARCHIVE_DIR_NAME = "COSEIS-ONE_STOP_SHOP"
ARCHIVE_URL_ROOT = f"https://aria-share.jpl.nasa.gov/{ARCHIVE_DIR_NAME}/"
