from typing import Dict, Any
import json
import re
import numpy as np
import xarray as xr
import rasterio
import uuid
import datetime as dt
import logging
from pathlib import Path
import time
from src.coherence_to_netcdf.io import load_yaml
from src.coherence_to_netcdf.coords import compute_coordinates, compute_latlon_2d
from src.coherence_to_netcdf.crs import build_cf_crs_attrs_from_rasterio, make_utm_to_latlon_transformer

logger = logging.getLogger(__name__)

def _parse_coherence_tif_name(tif_path: str):
    """Parse tile, track, and acquisition dates from the coherence GeoTIFF name."""
    stem = Path(tif_path).stem
    match = re.fullmatch(
        r"(?P<tile>[A-Za-z0-9]+)_(?P<track>\d+)_(?P<start>\d{8})_"
        r"(?P<end>\d{8})(?:_d\d+)?_VV_coherence",
        stem,
    )
    if match is None:
        raise ValueError(
            f"Could not derive product name from coherence GeoTIFF filename: {Path(tif_path).name}"
        )
    return match


def derive_product_stem_from_tif(tif_path: str) -> str:
    """Build the standardized product stem from a VV coherence GeoTIFF name."""
    match = _parse_coherence_tif_name(tif_path)

    return (
        f"S1_{match['tile']}_T{match['track']}_{match['start']}-"
        f"{match['end']}_coherence_backscatter"
    )


def derive_product_date_path_from_tif(tif_path: str) -> str:
    """Build a YYYY/MM/DD output subpath from the second acquisition date."""
    end_date = _parse_coherence_tif_name(tif_path)["end"]
    return f"{end_date[:4]}/{end_date[4:6]}/{end_date[6:8]}"


def derive_title_from_tif(tif_path: str) -> str:
    """Derive a readable, product-specific title from a coherence GeoTIFF filename."""
    return derive_product_stem_from_tif(tif_path).replace("_", " ")

def generate_nbs_id(filename):
    '''
    Generate a UUID with a reverse domain name as a prefix e.g. no.met.nbs:bb520b13-206a-5622-aba3-395ea5a59815
    v5 uuids are created as a function of a string. Here the product name (suffix removed) is used.
    The same id is created if the code is run again for the same product.
    '''
    product_name = filename.split('.')[0]
    rdn='no.met.nbs:' # reverse domain name
    nbs_uuid = uuid.uuid5(uuid.NAMESPACE_DNS, product_name)
    nbs_id = rdn + str(nbs_uuid)
    return nbs_id

def update_global_attributes(global_attributes, lat, lon):

    t0 = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    global_attributes.update({
        'date_metadata_modified': t0,
        'date_metadata_modified_type': 'Created',
        'date_created': t0,
        'history': f'{t0}: Converted from SAFE to NetCDF by NBS team.',
        'geospatial_lat_min': float(lat.min()),
        'geospatial_lat_max': float(lat.max()),
        'geospatial_lon_min': float(lon.min()),
        'geospatial_lon_max': float(lon.max()),
    })

    if global_attributes['geospatial_lat_max'] > 70:
        global_attributes['collection'] += ',SIOS'

    global_attributes['id'] = generate_nbs_id(global_attributes['title'])

    return global_attributes


def _normalize_product_identifier(identifier: str) -> str:
    """Return a Sentinel product name without the trailing SAFE suffix."""
    if identifier.endswith(".SAFE"):
        return identifier[:-5]
    return identifier


def _platform_name_from_product_identifier(identifier: str) -> str | None:
    """Map a Sentinel-1 product identifier prefix like S1C to a platform name."""
    product_name = _normalize_product_identifier(identifier)
    match = re.match(r"^(S1[A-D])", product_name)
    if not match:
        return None
    return f"Sentinel-{match.group(1)[1:]}"


def _extract_timestamps_from_product_identifier(identifier: str) -> tuple[str, str] | None:
    """Extract the first two acquisition timestamps from a Sentinel product identifier."""
    product_name = _normalize_product_identifier(identifier)
    timestamps = re.findall(r"\d{8}T\d{6}", product_name)
    if len(timestamps) < 2:
        return None

    start_timestamp, end_timestamp = timestamps[:2]
    start_iso = dt.datetime.strptime(start_timestamp, "%Y%m%dT%H%M%S").strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = dt.datetime.strptime(end_timestamp, "%Y%m%dT%H%M%S").strftime("%Y-%m-%dT%H:%M:%SZ")
    return start_iso, end_iso


def extract_acquisition_products_from_tif(tif_path: str) -> Dict[str, str]:
    """Extract earlier/later acquisition product names from TIFFTAG_IMAGEDESCRIPTION."""
    logger.debug("Reading acquisition metadata from GeoTIFF %s", tif_path)
    with rasterio.open(tif_path) as src:
        image_description = src.tags().get("TIFFTAG_IMAGEDESCRIPTION")

    if not image_description:
        logger.warning("No TIFFTAG_IMAGEDESCRIPTION found in %s", tif_path)
        return {}

    metadata = json.loads(image_description)

    acquisition_attrs: Dict[str, str] = {}
    for acquisition_key in ("earlier_acquisition", "later_acquisition"):
        acquisition = metadata.get(acquisition_key, {})
        identifiers = acquisition.get("source_product_identifiers") or []
        if identifiers:
            normalized_identifiers = [
                _normalize_product_identifier(identifier) for identifier in identifiers
            ]
            acquisition_attrs[f"{acquisition_key}_product_name"] = ", ".join(
                normalized_identifiers
            )

            platform_name = _platform_name_from_product_identifier(normalized_identifiers[0])
            if platform_name:
                acquisition_attrs[f"{acquisition_key}_platform_name"] = platform_name

            timestamps = _extract_timestamps_from_product_identifier(normalized_identifiers[0])
            if acquisition_key == "earlier_acquisition" and timestamps:
                acquisition_attrs["time_coverage_start"] = timestamps[0]
            if acquisition_key == "later_acquisition" and timestamps:
                acquisition_attrs["time_coverage_end"] = timestamps[1]

    return acquisition_attrs


def load_raster_as_dataarray(
    var_name: str,
    path: str,
    var_attrs_from_yaml: Dict[str, Any],
    time_value: float,
) -> xr.DataArray:
    """
    Load a single GeoTIFF as an xarray.DataArray with a time dimension.
    """
    read_started = time.perf_counter()
    logger.info("Reading variable %s from GeoTIFF %s", var_name, path)
    with rasterio.open(path) as src:
        data = src.read(1)
        x, y = compute_coordinates(src)

        expanded_data = np.expand_dims(data, axis=0)
        coords = {"time": np.array([time_value], dtype=np.float64), "x": x, "y": y}
        dims = ("time", "y", "x")

        da = xr.DataArray(
            expanded_data,
            dims=dims,
            coords=coords,
            name=var_name,
        )

        da.attrs.update(var_attrs_from_yaml or {})

    logger.info(
        "GeoTIFF read complete: variable=%s path=%s shape=%s dtype=%s duration_seconds=%.3f",
        var_name,
        path,
        data.shape,
        data.dtype,
        time.perf_counter() - read_started,
    )
    return da


def discover_tif_files(base_dir: str) -> Dict[str, str]:
    """
    Dynamically discover TIF files in base_dir and map them to variable names.
    
    Expected file patterns:
    - *VV_coherence.tif
    - *VV_gamma_nought.tif
    - *VH_gamma_nought.tif
    - *VV_sigma_nought.tif
    - *VH_sigma_nought.tif
    
    Returns a dict mapping variable names to file paths.
    Raises ValueError if required files are missing.
    """
    base_path = Path(base_dir)
    logger.info("Discovering required GeoTIFF inputs in %s", base_path)
    if not base_path.exists():
        raise ValueError(f"Base directory does not exist: {base_dir}")
    
    # Required product types
    required_products = {
        "VV_coherence",
        "VV_gamma_nought",
        "VH_gamma_nought",
        "VV_sigma_nought",
        "VH_sigma_nought",
    }
    
    input_files = {}
    tif_files = sorted(base_path.glob("*.tif"))
    
    if not tif_files:
        raise ValueError(f"No TIF files found in {base_dir}")
    logger.debug("Found %d TIFF file(s): %s", len(tif_files), [f.name for f in tif_files])
    
    # Map each product type to its corresponding file
    for product_type in required_products:
        matching = [f for f in tif_files if product_type in f.name]
        
        if not matching:
            raise ValueError(
                f"No TIF file found for '{product_type}' in {base_dir}. "
                f"Available files: {[f.name for f in tif_files]}"
            )
        if len(matching) > 1:
            raise ValueError(
                f"Multiple TIF files found for '{product_type}' in {base_dir}: "
                f"{[f.name for f in matching]}"
            )
        
        input_files[product_type] = str(matching[0])
    
    logger.info("Discovered %d required GeoTIFF inputs", len(input_files))
    for product_type, tif_path in input_files.items():
        logger.debug("Input mapping: %s=%s", product_type, tif_path)
    return input_files


def apply_compression(ds: xr.Dataset, compression_level: int = 2) -> xr.Dataset:
    """Apply zlib compression to the chunked variables used for NetCDF output."""
    for name in [
        "VV_coherence",
        "VV_gamma_nought",
        "VH_gamma_nought",
        "VV_sigma_nought",
        "VH_sigma_nought",
        "lat",
        "lon",
        "time_bnds",
    ]:
        if name in ds:
            ds[name].encoding.update({
                "zlib": True,
                "complevel": compression_level,
            })
    return ds


def build_dataset(base_dir: str, compression_level: int = 2) -> xr.Dataset:
    """
    Build the xarray.Dataset from GeoTIFFs in `base_dir`.
    Automatically discovers the required files:
    - *VV_coherence.tif
    - *VV_gamma_nought.tif
    - *VH_gamma_nought.tif
    - *VV_sigma_nought.tif
    - *VH_sigma_nought.tif
    """
    dataset_started = time.perf_counter()
    input_files = discover_tif_files(base_dir)

    var_attr_yaml_path = "config/variable_attributes.yaml"
    global_attr_yaml_path = "config/global_attributes.yaml"

    logger.info("Loading variable and global metadata configuration")
    variable_attrs_all = load_yaml(var_attr_yaml_path)
    global_attrs = load_yaml(global_attr_yaml_path)

    ref_tif = input_files["VV_coherence"]

    # Product-specific titles take precedence over the generic project defaults.
    global_attrs["title"] = derive_title_from_tif(ref_tif)
    global_attrs["title_no"] = global_attrs["title"].replace(
        "coherence backscatter", "koherens og tilbakespredning"
    )

    metadata_started = time.perf_counter()
    global_attrs.update(extract_acquisition_products_from_tif(ref_tif))
    logger.debug(
        "Acquisition metadata read complete: duration_seconds=%.3f",
        time.perf_counter() - metadata_started,
    )
    time_coverage_start = global_attrs["time_coverage_start"]
    time_coverage_end = global_attrs["time_coverage_end"]
    epoch = dt.datetime(1981, 1, 1)
    first_time = dt.datetime.strptime(time_coverage_start, "%Y-%m-%dT%H:%M:%SZ")
    last_time = dt.datetime.strptime(time_coverage_end, "%Y-%m-%dT%H:%M:%SZ")
    time_value = (first_time - epoch).total_seconds()
    time_bounds_value = np.array([[ (first_time - epoch).total_seconds(), (last_time - epoch).total_seconds() ]], dtype=np.float64)

    data_vars: Dict[str, xr.DataArray] = {}

    for var_name, tif_path in input_files.items():
        var_attrs = variable_attrs_all.get(var_name, {})
        da = load_raster_as_dataarray(var_name, tif_path, var_attrs, time_value=time_value)
        data_vars[var_name] = da

    ds = xr.Dataset(data_vars)
    ds["time_bnds"] = xr.DataArray(
        time_bounds_value,
        dims=("time", "nv"),
        attrs={
            "long_name": "time bounds",
            "units": "seconds since 1981-01-01 00:00:00",
        },
    )

    # Apply x/y/time attributes from config, if present
    x_attrs = variable_attrs_all.get("x", {})
    y_attrs = variable_attrs_all.get("y", {})
    time_attrs = variable_attrs_all.get("time", {})
    if "x" in ds.coords:
        ds.coords["x"].attrs.update(x_attrs)
    if "y" in ds.coords:
        ds.coords["y"].attrs.update(y_attrs)
    if "time" in ds.coords:
        ds.coords["time"].attrs.update(time_attrs)
        ds.coords["time"].attrs["bounds"] = "time_bnds"

    # CRS / grid_mapping
    first_path = next(iter(input_files.values()))
    logger.info("Computing 2D latitude/longitude coordinates from raster CRS")
    coordinates_started = time.perf_counter()
    with rasterio.open(first_path) as src:
        x = ds.coords["x"].values
        y = ds.coords["y"].values

        # Build transformer and CF CRS attrs using pyproj
        transformer = make_utm_to_latlon_transformer(src)
        lon2d, lat2d = compute_latlon_2d(x, y, transformer)
        crs_attrs = build_cf_crs_attrs_from_rasterio(src)
    logger.info(
        "Latitude/longitude coordinates computed: shape=%s duration_seconds=%.3f",
        lon2d.shape,
        time.perf_counter() - coordinates_started,
    )

    ds["lon"] = xr.DataArray(
        lon2d.astype(np.float32),
        dims=("y", "x"),
        attrs=variable_attrs_all.get("lon", {}),
    )
    ds["lat"] = xr.DataArray(
        lat2d.astype(np.float32),
        dims=("y", "x"),
        attrs=variable_attrs_all.get("lat", {}),
    )

    if crs_attrs:
        ds["crs"] = xr.DataArray(0, attrs=crs_attrs)
        for v in ds.data_vars:
            ds[v].attrs["grid_mapping"] = "crs"

    ds["VV_coherence"] = ds["VV_coherence"].chunk({"time": 1, "y": 2500, "x": 2500})
    ds["VV_gamma_nought"] = ds["VV_gamma_nought"].chunk({"time": 1, "y": 2500, "x": 2500})
    ds["VH_gamma_nought"] = ds["VH_gamma_nought"].chunk({"time": 1, "y": 2500, "x": 2500})
    ds["VV_sigma_nought"] = ds["VV_sigma_nought"].chunk({"time": 1, "y": 2500, "x": 2500})
    ds["VH_sigma_nought"] = ds["VH_sigma_nought"].chunk({"time": 1, "y": 2500, "x": 2500})
    ds["lat"] = ds["lat"].chunk({"y": 2500, "x": 2500})
    ds["lon"] = ds["lon"].chunk({"y": 2500, "x": 2500})

    logger.debug("Applying chunking and compression level %d", compression_level)
    ds = apply_compression(ds, compression_level=compression_level)

    global_attrs = update_global_attributes(global_attrs, ds["lat"], ds["lon"])
    ds.attrs.update(global_attrs)

    logger.info(
        "Dataset construction complete: dimensions=%s variables=%d duration_seconds=%.3f",
        dict(ds.sizes),
        len(ds.data_vars),
        time.perf_counter() - dataset_started,
    )
    return ds