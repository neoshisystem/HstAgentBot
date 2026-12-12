"""Exact-byte receipt evidence. A comparison is advisory, never a payment decision."""

import asyncio
import hashlib
import config

RECEIPT_FILE_MAX_BYTES = config.RECEIPT_FILE_MAX_BYTES
RECEIPT_FILE_DOWNLOAD_TIMEOUT_SECONDS = config.RECEIPT_FILE_DOWNLOAD_TIMEOUT_SECONDS
RECEIPT_FILE_MATCH_LIMIT = config.RECEIPT_FILE_MATCH_LIMIT


async def fingerprint_photo(bot, photo):
    """Read a Telegram Photo through its issuing bot, within one shared deadline."""
    async def read():
        maximum = RECEIPT_FILE_MAX_BYTES
        if (getattr(photo, "file_size", None) or 0) > maximum:
            return None
        remote = await bot.get_file(photo.file_id)
        if (getattr(remote, "file_size", None) or 0) > maximum:
            return None
        contents = await remote.download_as_bytearray()
        if not 0 < len(contents) <= maximum:
            return None
        return hashlib.sha256(contents).digest()

    try:
        return await asyncio.wait_for(read(), timeout=RECEIPT_FILE_DOWNLOAD_TIMEOUT_SECONDS)
    except Exception:
        # Telegram can expire or reject a file ID. Missing evidence is not a
        # reason to refuse the receipt, and transport errors can contain URLs.
        return None


def remember(conn, *, receipt_id, bot_id, merchant_key, fingerprint):
    if fingerprint is None:
        return
    if not isinstance(fingerprint, bytes) or len(fingerprint) != 32:
        raise ValueError("receipt fingerprint must be a SHA-256 digest")
    conn.execute(
        "INSERT INTO receipt_file_fingerprints(receipt_id,source_bot_id,merchant_key,sha256) "
        "VALUES(?,?,?,?) ON CONFLICT(receipt_id) DO NOTHING",
        (receipt_id, bot_id, merchant_key, fingerprint),
    )


def matches(conn, *, receipt_id, bot_id, merchant_key, root):
    # The target receipt has already been authorized. Apply both comparison
    # predicates before ordering/limiting so other owners cannot affect results.
    scope = "" if root else "AND prior.source_bot_id=target.source_bot_id AND prior.merchant_key=target.merchant_key "
    return [dict(row) for row in conn.execute(
        "SELECT r.tracking_code,r.status FROM receipt_file_fingerprints target "
        "JOIN receipt_file_fingerprints prior ON prior.sha256=target.sha256 AND prior.receipt_id<>target.receipt_id "
        "JOIN payment_receipts r ON r.id=prior.receipt_id "
        "WHERE target.receipt_id=? AND target.source_bot_id=? AND target.merchant_key=? "
        + scope + "ORDER BY prior.receipt_id DESC LIMIT ?",
        (receipt_id, bot_id, merchant_key, RECEIPT_FILE_MATCH_LIMIT),
    )]
