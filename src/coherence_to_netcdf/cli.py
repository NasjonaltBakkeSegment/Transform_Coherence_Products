import argparse
from pathlib import Path

from src.coherence_to_netcdf.dataset import (
    build_dataset,
    derive_product_date_path_from_tif,
    derive_product_stem_from_tif,
    discover_tif_files,
)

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
        help="Output NetCDF file path. Defaults to S1_COH/YYYY/MM/DD/<product_name>.nc.",
    )
    parser.add_argument(
        "--compression-level",
        type=int,
        default=2,
        help="Compression level to use for NetCDF variables written with zlib; default is 2.",
    )

    args = parser.parse_args(argv)

    # Normalize base dir because downstream path-building expects a trailing separator.
    base_dir = args.base_dir if args.base_dir.endswith('/') else f"{args.base_dir}/"

    ds = build_dataset(base_dir=base_dir, compression_level=args.compression_level)

    title = ds.attrs.get("title")
    if title is None:
        raise ValueError(
            "Dataset has no 'title' attribute. Either add one in global_attributes.yaml "
            "or implement title derivation in build_dataset."
        )

    if args.output is None:
        coherence_tif = discover_tif_files(base_dir)["VV_coherence"]
        date_path = derive_product_date_path_from_tif(coherence_tif)
        stem = derive_product_stem_from_tif(coherence_tif)
        output_dir = Path("S1_COH") / date_path
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = str(output_dir / f"{stem}.nc")
    else:
        output_path = args.output

    ds.to_netcdf(output_path)
    print(f"NetCDF written to: {output_path}")
    return output_path