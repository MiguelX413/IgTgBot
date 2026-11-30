from unittest.mock import MagicMock

from telegram import InputFile


def download_response(url, **kwargs):
    response = MagicMock()
    response.__enter__.return_value = response
    response.headers = {"Content-Type": "application/octet-stream"}
    response.iter_content.return_value = [url.encode()]
    return response


def source(value):
    """The mock download uses the URL itself as its file contents."""
    return value.input_file_content.decode() if isinstance(value, InputFile) else value
