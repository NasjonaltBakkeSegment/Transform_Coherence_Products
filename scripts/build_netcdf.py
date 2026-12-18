#!/usr/bin/env python3
"""
Build NetCDF from SAR GeoTIFFs.

Usage:
    python scripts/build_netcdf.py --base-dir coherence_products/dsc/081/W01N67/20250820/
    python scripts/build_netcdf.py --base-dir <path> --output-stem product_name
"""
import argparse
import logging
import re
import sys
import time
from pathlib import Path

# Add parent directory to path for imports
repo_root = Path(__file__).parent.parent
sys.path.insert(0, str(repo_root))

from src.coherence_to_netcdf.dataset import (
    build_dataset,
    derive_product_date_path_from_tif,
    discover_tif_files,
)
from src.coherence_to_netcdf.logging_utils import configure_logging

logger = logging.getLogger(__name__)


def sanitize_title_for_filename(title: str) -> str:
    """Convert dataset title to a valid filename."""
    s = title.replace("–", "-").strip()
    s = s.replace(" ", "_")
    s = re.sub(r"[^A-Za-z0-9_.-]+", "", s)
    return s


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build NetCDF from SAR GeoTIFFs.")
    parser.add_argument(
        "--base-dir",
        default="coherence_products/dsc/081/W01N67/20250820/",
        help="Base directory containing the GeoTIFFs.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Explicit output NetCDF file path; overrides --output-dir and --output-stem.",
    )
    parser.add_argument(
        "--output-dir",
        default="S1_COH",
        help="Directory for generated output files when --output is not given.",
    )
    parser.add_argument(
        "--output-stem",
        default=None,
        help="Output filename without its .nc extension; defaults to the sanitized dataset title.",
    )
    parser.add_argument(
        "--compression-level",
        type=int,
        default=7,
        help="Compression level to use for NetCDF variables written with zlib; default is 7.",
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
        default="INFO",
        help="Logging verbosity (default: INFO).",
    )

    args = parser.parse_args(argv)
    configure_logging(args.log_level)

    # Normalize base dir because downstream path-building expects a trailing separator.
    base_dir = args.base_dir if args.base_dir.endswith('/') else f"{args.base_dir}/"

    build_started = time.perf_counter()
    logger.info("Building dataset from GeoTIFFs in %s", base_dir)
    ds = build_dataset(base_dir=base_dir, compression_level=args.compression_level)
    logger.info(
        "Dataset assembled: dimensions=%s variables=%s duration_seconds=%.3f",
        dict(ds.sizes),
        list(ds.data_vars),
        time.perf_counter() - build_started,
    )

    title = ds.attrs.get("title")
    if title is None:
        raise ValueError(
            "Dataset has no 'title' attribute. Either add one in global_attributes.yaml "
            "or implement title derivation in build_dataset."
        )

    if args.output is None:
        coherence_tif = discover_tif_files(base_dir)["VV_coherence"]
        date_path = derive_product_date_path_from_tif(coherence_tif)
        output_dir = Path(args.output_dir) / date_path
        output_dir.mkdir(parents=True, exist_ok=True)
        stem = args.output_stem or sanitize_title_for_filename(title)
        output_path = str(output_dir / f"{stem}.nc")
    else:
        output_path = args.output

    write_started = time.perf_counter()
    logger.info("Writing NetCDF variables %s to %s", list(ds.data_vars), output_path)
    ds.to_netcdf(output_path)
    logger.info(
        "NetCDF write complete: path=%s duration_seconds=%.3f",
        output_path,
        time.perf_counter() - write_started,
    )
    return output_path


if __name__ == "__main__":
    main()
