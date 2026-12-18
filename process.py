#!/usr/bin/env python3
"""
Process SAR coherence products: GeoTIFFs → NetCDF → MMD (optional).

This is the main production entry point. It orchestrates the complete pipeline
with intelligent caching and conditional execution.

Usage:
    # Create NetCDF only (default behavior)
    python process.py --base-dir coherence_products/dsc/081/W01N67/20250820/
    
    # Force recreate everything
    python process.py --base-dir <path> --overwrite
    
    # Create NetCDF and MMD
    python process.py --base-dir <path> --create-mmd
    
    # Force MMD recreation only (NetCDF must exist)
    python process.py --base-dir <path> --create-mmd --overwrite
    
    # Custom output locations
    python process.py --base-dir <path> \
                     --netcdf-output S1_COH/YYYY/MM/DD/custom.nc \
                     --mmd-output S1_COH/YYYY/MM/DD/custom.xml \
                     --create-mmd

Exit codes:
    0 = Success (files created or already exist)
    1 = Error (missing required file, invalid input, etc.)
    2 = Skipped (file exists and --overwrite not specified)
"""

import argparse
import logging
import sys
import time
from pathlib import Path

# Add repo root to path
repo_root = Path(__file__).parent
sys.path.insert(0, str(repo_root))

from scripts.build_netcdf import main as build_netcdf_main
from scripts.create_mmd import run_create_mmd, update_config
from src.coherence_to_netcdf.dataset import (
    derive_product_date_path_from_tif,
    derive_product_stem_from_tif,
    discover_tif_files,
)
from src.coherence_to_netcdf.logging_utils import configure_logging

logger = logging.getLogger(__name__)


def parse_args(argv=None):
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description='Process SAR coherence products: GeoTIFFs → NetCDF → MMD (optional).',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # NetCDF only (default)
  python process.py --base-dir coherence_products/dsc/081/W01N67/20250820/
  
  # Create both NetCDF and MMD
    python process.py --base-dir <path> --create-mmd
  
  # Force recreation
    python process.py --base-dir <path> --create-mmd --overwrite
        """,
    )
    
    parser.add_argument(
        '--base-dir',
        default='coherence_products/dsc/081/W01N67/20250820/',
        help='Base directory containing input GeoTIFFs.',
    )
    
    parser.add_argument(
        '--netcdf-output',
        default=None,
        help='NetCDF output path. Defaults to S1_COH/YYYY/MM/DD/<derived_name>.nc',
    )
    
    parser.add_argument(
        '--mmd-output',
        default=None,
        help='MMD output path. Defaults beside the NetCDF as <derived_name>.xml',
    )

    parser.add_argument(
        '--compression-level',
        type=int,
        default=7,
        help='NetCDF compression level (default: 7).',
    )
    
    parser.add_argument(
        '--create-mmd',
        action='store_true',
        help='Create/update MMD after NetCDF (optional, disabled by default).',
    )
    
    parser.add_argument(
        '--overwrite',
        action='store_true',
        help='Force creation/recreation even if output files already exist.',
    )
    
    parser.add_argument(
        '--verbose',
        action='store_true',
        help='Enable debug-level logging.',
    )

    parser.add_argument(
        '--log-level',
        choices=('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'),
        default='INFO',
        help='Logging verbosity (default: INFO). --verbose is an alias for DEBUG.',
    )
    
    return parser.parse_args(argv)


def path_exists(path_str):
    """Check if a file or directory exists."""
    return Path(path_str).exists() if path_str else False


def derive_mmd_path_from_netcdf(netcdf_path):
    """Derive an adjacent MMD path from a NetCDF path."""
    if netcdf_path is None:
        return 'output.xml'
    return str(Path(netcdf_path).with_suffix('.xml'))


def main(argv=None):
    """
    Main production orchestrator.
    
    Returns:
        0 = Success
        1 = Error
        2 = Skipped (output exists, not overwriting)
    """
    args = parse_args(argv)
    configure_logging('DEBUG' if args.verbose else args.log_level)
    pipeline_started = time.perf_counter()
    logger.info(
        'Processing started: base_dir=%s netcdf_output=%s create_mmd=%s compression_level=%s',
        args.base_dir,
        args.netcdf_output or '<derived>',
        args.create_mmd,
        args.compression_level,
    )
    
    # ========== STEP 1: Build NetCDF ==========
    coherence_tif = discover_tif_files(args.base_dir)['VV_coherence']
    derived_stem = derive_product_stem_from_tif(coherence_tif)
    product_date_path = derive_product_date_path_from_tif(coherence_tif)
    netcdf_path = args.netcdf_output or str(
        Path('S1_COH') / product_date_path / f'{derived_stem}.nc'
    )
    
    # Determine if NetCDF should be skipped
    skip_netcdf = path_exists(netcdf_path) and not args.overwrite
    
    if skip_netcdf:
        logger.info('[SKIP] NetCDF already exists: %s', netcdf_path)
    else:
        if args.overwrite and path_exists(netcdf_path):
            logger.info('[OVERWRITE] Removing existing NetCDF: %s', netcdf_path)
            Path(netcdf_path).unlink()

        Path(netcdf_path).parent.mkdir(parents=True, exist_ok=True)

        logger.info('[BUILD] Creating NetCDF from %s', args.base_dir)
        
        build_args = [
            '--base-dir', args.base_dir,
            '--compression-level', str(args.compression_level),
        ]
        build_args.extend(['--output', netcdf_path])
        
        netcdf_started = time.perf_counter()
        try:
            netcdf_path = build_netcdf_main(build_args)
            logger.info(
                'NetCDF build complete: path=%s duration_seconds=%.3f',
                netcdf_path,
                time.perf_counter() - netcdf_started,
            )
        except Exception:
            logger.exception('NetCDF build failed for input directory %s', args.base_dir)
            return 1
    
    # ========== STEP 2: Build MMD (optional) ==========
    if args.create_mmd:
        mmd_path = args.mmd_output or derive_mmd_path_from_netcdf(netcdf_path)
        mmd_output_dir = Path(mmd_path).parent
        mmd_output_dir.mkdir(parents=True, exist_ok=True)
        mmd_exists = path_exists(mmd_path)
        
        if mmd_exists and not args.overwrite:
            logger.info('[SKIP] MMD already exists: %s', mmd_path)
        else:
            if args.overwrite and mmd_exists:
                logger.info('[OVERWRITE] Removing existing MMD: %s', mmd_path)
                Path(mmd_path).unlink()

            logger.info('[BUILD] Creating MMD from %s', netcdf_path)
            
            mmd_started = time.perf_counter()
            try:
                mmd_path = run_create_mmd(
                    input_file=netcdf_path,
                    output_path=str(mmd_output_dir),
                    mmd_cfg=update_config.get('mmd_update', {}),
                )
                logger.info(
                    'MMD creation complete: path=%s duration_seconds=%.3f',
                    mmd_path,
                    time.perf_counter() - mmd_started,
                )
            except Exception:
                logger.exception('MMD creation failed for NetCDF %s', netcdf_path)
                return 1
    
    logger.info('Processing complete: duration_seconds=%.3f', time.perf_counter() - pipeline_started)
    return 0


if __name__ == '__main__':
    exit_code = main()
    sys.exit(exit_code)
