"""Helpers shared by all scrapers."""


def spreadsheet_value(value):
    """Neutralise CSV formula injection when the file is opened in Excel/Sheets."""
    text = str(value)
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) or text.startswith(('\t', '\r', '\n')) else text
