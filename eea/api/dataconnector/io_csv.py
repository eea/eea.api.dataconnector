"""CSV reader/writer that handles NULL values."""

import csv
from io import StringIO

NULL = "NULL"
CSV_ENCODINGS = ("utf-8-sig", "cp1252", "iso-8859-1", "latin1")


class CsvWriter:
    """CSV writer that handles NULL values."""

    def __init__(self, *args, **kwrds):
        dialect = csv.excel
        self.csv_writer = csv.writer(*args, dialect=dialect, **kwrds)

    def __getattr__(self, name):
        return getattr(self.csv_writer, name)

    def writerow(self, row):
        """Write a single row to the CSV file."""
        self.csv_writer.writerow([item if item is not None else NULL for item in row])

    def writerows(self, rows):
        """Write multiple rows to the CSV file."""
        for row in rows:
            self.writerow(row)


class CsvReader:
    """CSV reader that handles NULL values."""

    def __init__(self, *args, **kwrds):
        try:
            inputEntity = args[0] or kwrds.get("csvfile")
            sample = inputEntity.read(1024)
            inputEntity.seek(0)
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except (csv.Error, TypeError):
            # No dialect found, use default
            dialect = csv.excel
        self.csv_reader = csv.reader(*args, dialect=dialect, **kwrds)

    def __getattr__(self, name):
        return getattr(self.csv_reader, name)

    def __iter__(self):
        rows = iter(self.csv_reader)
        for row in rows:
            yield [item if item != NULL else None for item in row]


def decode_csv_bytes(data):
    """Decode raw CSV bytes using the supported encoding fallback order."""
    if not data:
        return None
    for encoding in CSV_ENCODINGS:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def open_csv_reader(file_obj):
    """Return a CsvReader over ``file_obj``, or None when missing or undecodable."""
    data = getattr(file_obj, "data", None)
    text = decode_csv_bytes(data)
    if text is None:
        return None
    return CsvReader(StringIO(text))


def iter_csv_rows(file_obj):
    """Return an iterator of non-empty CSV rows, or None when unreadable."""
    reader = open_csv_reader(file_obj)
    if reader is None:
        return None
    return (row for row in reader if row)


def read_csv_headers(file_obj):
    """Return the non-empty header column names for a CSV file object."""
    rows = iter_csv_rows(file_obj)
    if rows is None:
        return ()
    try:
        header_row = next(rows, None)
    except csv.Error:
        return ()
    if not header_row:
        return ()
    return tuple(col for col in header_row if col)
