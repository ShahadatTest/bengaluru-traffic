"""Merge the Lambda collector's S3 samples with local data/travel_times.csv.

Usage:
    python fetch_s3.py <bucket-name>      # bucket name is printed by `terraform output`
"""

import csv
import io
import os
import sys
import tempfile
from pathlib import Path

import boto3
from filelock import FileLock

import config
from providers import CSV_FIELDS


def merge_rows(reader, rows, fields):
    fields.update(dict.fromkeys(reader.fieldnames or ()))
    for row in reader:
        if None in row:
            raise ValueError("CSV row contains more fields than its header")
        key = (row["timestamp"], row["direction"], int(row["seg_order"]))
        # Prefer the existing local values when merging a sample found in both sources.
        rows.setdefault(key, {}).update({name: value for name, value in row.items() if value not in (None, "")})


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    bucket = sys.argv[1]
    s3 = boto3.client("s3", region_name=config.AWS_REGION)
    rows, files = {}, 0
    fields = dict.fromkeys(CSV_FIELDS)
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="raw/"):
        for obj in page.get("Contents", []):
            body = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read().decode()
            # DictReader so files written before new columns were added still line up.
            merge_rows(csv.DictReader(io.StringIO(body)), rows, fields)
            files += 1

    path = Path(config.DATA_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(f"{path}.lock"):
        if path.exists():
            with path.open(newline="", encoding="utf-8") as existing:
                merge_rows(csv.DictReader(existing), rows, fields)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", dir=path.parent, newline="", encoding="utf-8", delete=False,
            ) as temp:
                temp_path = Path(temp.name)
                writer = csv.DictWriter(temp, list(fields))
                writer.writeheader()
                writer.writerows(rows[key] for key in sorted(rows))
            os.replace(temp_path, path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
    print(f"Merged {files} samples ({len(rows)} rows) into {config.DATA_FILE}")


if __name__ == "__main__":
    main()
