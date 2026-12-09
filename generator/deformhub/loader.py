"""
Data loader for ARIA COSEIS earthquake displacement products
"""

import os
import requests
import xarray as xr
import rioxarray as rxr
from pathlib import Path
from typing import Optional, Union, Dict


class ARIADisplacementLoader:
    """
    Loader for ARIA COSEIS NetCDF displacement products.

    Handles downloading and loading earthquake displacement data from
    ARIA's COSEIS-ONE_STOP_SHOP repository.
    """

    def __init__(self, cache_dir: Optional[str] = None):
        """
        Initialize the loader.

        Args:
            cache_dir: Directory to cache downloaded files.
                      Defaults to './data/cache'
        """
        if cache_dir is None:
            cache_dir = os.path.join(os.getcwd(), 'data', 'cache')

        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def load_from_url(
        self,
        url: str,
        use_cache: bool = True,
        chunk_size: int = 8192
    ) -> xr.Dataset:
        """
        Load displacement data from a URL.

        Args:
            url: URL to the NetCDF file
            use_cache: Whether to cache the downloaded file
            chunk_size: Download chunk size in KB

        Returns:
            xarray.Dataset containing the displacement data
        """
        filename = url.split('/')[-1]
        cache_path = self.cache_dir / filename

        if use_cache and cache_path.exists():
            print(f"Loading from cache: {cache_path}")
            return self._load_netcdf(cache_path)

        print(f"Downloading: {url}")
        print(f"File size: ~2GB - this may take several minutes...")

        response = requests.get(url, stream=True, timeout=(10, 60))
        response.raise_for_status()

        total_size = int(response.headers.get('content-length', 0))
        downloaded = 0

        with open(cache_path, 'wb') as f:
            for chunk in response.iter_content(chunk_size=chunk_size * 1024):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total_size > 0:
                        progress = (downloaded / total_size) * 100
                        print(f"\rProgress: {progress:.1f}%", end='', flush=True)

        print("\nDownload complete!")
        return self._load_netcdf(cache_path)

    def load_from_file(self, filepath: Union[str, Path]) -> xr.Dataset:
        """
        Load displacement data from a local file.

        Args:
            filepath: Path to the NetCDF file

        Returns:
            xarray.Dataset containing the displacement data
        """
        return self._load_netcdf(filepath)

    def _load_netcdf(self, filepath: Union[str, Path]) -> xr.Dataset:
        """
        Load and validate a NetCDF file.

        Args:
            filepath: Path to the NetCDF file

        Returns:
            xarray.Dataset containing the displacement data
        """
        print(f"Loading NetCDF file: {filepath}")
        ds = xr.open_dataset(filepath)

        print("\nDataset Information:")
        print(f"  Dimensions: {dict(ds.dims)}")
        print(f"  Variables: {list(ds.data_vars)}")
        print(f"  Coordinates: {list(ds.coords)}")

        return ds

    def _get_local_path(self, filepath_or_url: Union[str, Path]) -> Path:
        """
        Convert URL to local cached path or return local path as-is.

        Args:
            filepath_or_url: URL or local file path

        Returns:
            Path object to local file
        """
        filepath_str = str(filepath_or_url)

        # Check if it's a URL
        if filepath_str.startswith('http://') or filepath_str.startswith('https://'):
            # Download and cache
            filename = filepath_str.split('/')[-1]
            cache_path = self.cache_dir / filename

            # Check if cached file exists and is valid
            if cache_path.exists():
                # Verify the cached file is complete by checking size
                try:
                    response = requests.head(filepath_or_url, timeout=10)
                    expected_size = int(response.headers.get('content-length', 0))
                    actual_size = cache_path.stat().st_size

                    if expected_size > 0 and actual_size == expected_size:
                        print(f"Using cached file: {cache_path} ({actual_size / 1e9:.2f} GB)")
                        return cache_path
                    else:
                        print(f"⚠️  Cached file incomplete: {actual_size / 1e9:.2f} GB / {expected_size / 1e9:.2f} GB")
                        print(f"Deleting and re-downloading...")
                        cache_path.unlink()
                except Exception as e:
                    print(f"Warning: Could not verify cached file: {e}")
                    print(f"Using cached file anyway: {cache_path}")
                    return cache_path

            print(f"Downloading from URL: {filepath_or_url}")
            print("This may take several minutes...")

            response = requests.get(filepath_or_url, stream=True, timeout=(10, 60))
            response.raise_for_status()

            total_size = int(response.headers.get('content-length', 0))
            downloaded = 0

            # Use temporary file during download
            temp_path = cache_path.with_suffix('.tmp')

            try:
                with open(temp_path, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=8192 * 1024):
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
                            if total_size > 0:
                                progress = (downloaded / total_size) * 100
                                print(f"\rProgress: {progress:.1f}% ({downloaded / 1e9:.2f} / {total_size / 1e9:.2f} GB)", end='', flush=True)

                print("\n")

                # Verify download completed successfully
                if total_size > 0 and downloaded != total_size:
                    raise RuntimeError(f"Download incomplete: {downloaded} / {total_size} bytes")

                # Move temp file to final location
                temp_path.rename(cache_path)
                print(f"✓ Download complete! Saved to {cache_path} ({downloaded / 1e9:.2f} GB)")

            except Exception as e:
                # Clean up temp file on error
                if temp_path.exists():
                    temp_path.unlink()
                raise e

            return cache_path
        else:
            # It's a local path
            return Path(filepath_str)

    def load_los_displacement(self, filepath_or_url: Union[str, Path]) -> xr.DataArray:
        """
        Load LOS (Line of Sight) displacement from ARIA COSEIS NetCDF file.

        Args:
            filepath_or_url: Path or URL to the NetCDF file

        Returns:
            xarray.DataArray containing LOS displacement data
        """
        local_path = self._get_local_path(filepath_or_url)
        print(f"Loading LOS displacement from: {local_path}")
        los = rxr.open_rasterio(
            f'NETCDF:"{local_path}":/science/grids/data/losDisplacement'
        ).squeeze()
        return los

    def load_connected_components(self, filepath_or_url: Union[str, Path]) -> xr.DataArray:
        """
        Load connected components mask from ARIA COSEIS NetCDF file.

        Args:
            filepath_or_url: Path or URL to the NetCDF file

        Returns:
            xarray.DataArray containing connected components
        """
        local_path = self._get_local_path(filepath_or_url)
        print(f"Loading connected components from: {local_path}")
        conn_comp = rxr.open_rasterio(
            f'NETCDF:"{local_path}":/science/grids/data/connectedComponents'
        ).squeeze()
        return conn_comp

    def load_range_offsets(self, filepath_or_url: Union[str, Path]) -> xr.DataArray:
        """
        Load range pixel offsets from ARIA COSEIS NetCDF file.

        Args:
            filepath_or_url: Path or URL to the NetCDF file

        Returns:
            xarray.DataArray containing range pixel offsets
        """
        local_path = self._get_local_path(filepath_or_url)
        print(f"Loading range offsets from: {local_path}")
        range_off = rxr.open_rasterio(
            f'NETCDF:"{local_path}":/science/grids/data/rangePixelOffsets'
        ).squeeze()
        return range_off

    def load_azimuth_offsets(self, filepath_or_url: Union[str, Path]) -> xr.DataArray:
        """
        Load azimuth pixel offsets from ARIA COSEIS NetCDF file.

        Args:
            filepath_or_url: Path or URL to the NetCDF file

        Returns:
            xarray.DataArray containing azimuth pixel offsets
        """
        local_path = self._get_local_path(filepath_or_url)
        print(f"Loading azimuth offsets from: {local_path}")
        azimuth_off = rxr.open_rasterio(
            f'NETCDF:"{local_path}":/science/grids/data/azimuthPixelOffsets'
        ).squeeze()
        return azimuth_off

    def load_all_products(self, filepath_or_url: Union[str, Path]) -> Dict[str, xr.DataArray]:
        """
        Load all available displacement products from ARIA COSEIS NetCDF file.

        Args:
            filepath_or_url: Path or URL to the NetCDF file

        Returns:
            Dictionary containing all displacement products
        """
        local_path = self._get_local_path(filepath_or_url)
        print(f"Loading all products from: {local_path}")
        products = {}

        try:
            products['los_displacement'] = self.load_los_displacement(local_path)
        except Exception as e:
            print(f"  Warning: Could not load LOS displacement: {e}")

        try:
            products['connected_components'] = self.load_connected_components(local_path)
        except Exception as e:
            print(f"  Warning: Could not load connected components: {e}")

        try:
            products['range_offsets'] = self.load_range_offsets(local_path)
        except Exception as e:
            print(f"  Warning: Could not load range offsets: {e}")

        try:
            products['azimuth_offsets'] = self.load_azimuth_offsets(local_path)
        except Exception as e:
            print(f"  Warning: Could not load azimuth offsets: {e}")

        return products

    def get_displacement_info(self, dataset: xr.Dataset) -> dict:
        """
        Extract metadata and information from the displacement dataset.

        Args:
            dataset: xarray.Dataset containing displacement data

        Returns:
            Dictionary with dataset information
        """
        info = {
            'dimensions': dict(dataset.dims),
            'variables': list(dataset.data_vars),
            'coordinates': list(dataset.coords),
            'attributes': dict(dataset.attrs),
            'spatial_extent': {
                'lon_min': float(dataset.coords['longitude'].min()),
                'lon_max': float(dataset.coords['longitude'].max()),
                'lat_min': float(dataset.coords['latitude'].min()),
                'lat_max': float(dataset.coords['latitude'].max()),
            }
        }

        return info
