from urllib.parse import quote, unquote

BAD_FS_CHARS = set("<>:/\\|?*%") | {chr(c) for c in range(32)}
BAD_FS_CHARS_TABLE = {ord(c): quote(c) for c in BAD_FS_CHARS}


def encode_fs_name(name: str) -> str:
    return name.translate(BAD_FS_CHARS_TABLE)


def decode_fs_name(name: str) -> str:
    return unquote(name)
