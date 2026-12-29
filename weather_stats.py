import argparse
import datetime
import logging
import sys
from typing import Any, Dict, Optional, Tuple

import numpy as np
import requests
from geopy.distance import geodesic
from geopy.geocoders import Nominatim

logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
logger = logging.getLogger(__name__)

WFS_URL = "https://opendata.meteo.be/geoserver/wfs"


def get_nearest_station(lat: float, lon: float) -> Tuple[Dict[str, Any], float]:
    """
    Find the nearest weather station to the given coordinates.

    Parameters
    ----------
    lat : float
        Latitude of the target location.
    lon : float
        Longitude of the target location.

    Returns
    -------
    station : dict
        Properties of the nearest weather station.
    distance : float
        Distance to the nearest station in kilometers.

    Raises
    ------
    requests.HTTPError
        If the WFS request fails.
    """
    params = {
        "service": "WFS",
        "version": "2.0.0",
        "request": "GetFeature",
        "typeName": "aws:aws_station",
        "outputFormat": "application/json"
    }
    response = requests.get(WFS_URL, params=params)
    response.raise_for_status()
    data = response.json()

    stations = data["features"]
    nearest_station = None
    min_dist = float("inf")

    target_coords = (lat, lon)

    for feature in stations:
        station_coords = (feature["geometry"]["coordinates"][1], feature["geometry"]["coordinates"][0])
        dist = geodesic(target_coords, station_coords).kilometers
        if dist < min_dist:
            min_dist = dist
            nearest_station = feature["properties"]

    if nearest_station is None:
        logger.error("No weather stations found in the dataset.")
        sys.exit(1)

    return nearest_station, min_dist


def fetch_weather_data(station_code: int, month: int, day: int) -> Dict[str, Any]:
    """
    Fetch hourly weather data for a specific station, across the past ten years for a given month and day.

    Parameters
    ----------
    station_code : int
        The code of the weather station.
    month : int
        The month of the year (1-12).
    day : int
        The day of the month (1-31).

    Returns
    -------
    data : dict
        The GeoJSON FeatureCollection containing the weather data.

    Raises
    ------
    requests.HTTPError
        If the WFS request fails.
    """
    all_features = []
    # Query year by year since month() and day() functions are not supported by the WFS
    current_year = datetime.datetime.now().year
    for year in range(current_year - 10, current_year + 1):
        start_time = f"{year}-{month:02d}-{day:02d}T00:00:00Z"
        end_time = f"{year}-{month:02d}-{day:02d}T23:59:59Z"

        cql_filter = f"code={station_code} AND timestamp DURING {start_time}/{end_time}"

        params = {
            "service": "WFS",
            "version": "2.0.0",
            "request": "GetFeature",
            "typeName": "aws:aws_1day",
            "outputFormat": "application/json",
            "CQL_FILTER": cql_filter
        }

        try:
            response = requests.get(WFS_URL, params=params)
            response.raise_for_status()
            data = response.json()
            all_features.extend(data.get("features", []))
        except requests.HTTPError as e:
            logger.warning(f"Failed to fetch weather data for {year}-{month:02d}-{day:02d}: {e}")
            continue
        except Exception as e:
            logger.warning(f"An error occurred for {year}-{month:02d}-{day:02d}: {e}")
            continue

    return {"type": "FeatureCollection", "features": all_features}


def calculate_stats(data: Dict[str, Any], field_name: str) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """
    Calculate the median and interquartile range (IQR) and probability of being
    strictly positive for a specific field in the weather data.

    Parameters
    ----------
    data : dict
        The GeoJSON FeatureCollection containing the weather data.
    field_name : str
        The name of the property to calculate statistics for.

    Returns
    -------
    median : float, optional
        The median value of the field, or None if no data points exist.
    iqr : float, optional
        The interquartile range of the field, or None if no data points exist.
    pos_prob : float, optional
        The probability of the field to be strictly positive, or None if no data points.
    """
    values = [f["properties"][field_name] for f in data["features"] if f["properties"][field_name] is not None]
    if not values:
        return None, None, None

    median = np.median(values)
    q1 = np.percentile(values, 25)
    q3 = np.percentile(values, 75)
    iqr = q3 - q1
    pos_prob = len([x for x in values if x > 0.]) / len(values)
    return float(median), float(iqr), pos_prob

def main():
    parser = argparse.ArgumentParser(description="Query historical hourly weather data from RMI Belgium.")
    parser.add_argument("date", help="Date in YYYY-MM-DD or MM-DD format (year is ignored for stats)")
    parser.add_argument("place", help="Place name")
    args = parser.parse_args()
    # Parse month and day from input date
    try:
        date_split = args.date.split('-')
        if len(date_split) == 3:
            dt = datetime.datetime.strptime(args.date, "%Y-%m-%d")
            month, day = dt.month, dt.day
        else:
            month, day = [int(x) for x in date_split]
    except ValueError:
        logger.error("Invalid date format. Please use YYYY-MM-DD or MM-DD.")
        sys.exit(1)

    # 1. Geocode place
    geolocator = Nominatim(user_agent="weather_stats_script")
    location = geolocator.geocode(args.place)
    if not location:
        logger.error(f"Could not find location for '{args.place}'")
        sys.exit(1)

    logger.info(f"Location found: {location.address} ({location.latitude}, {location.longitude})")

    # 2. Find nearest station
    try:
        station, distance = get_nearest_station(location.latitude, location.longitude)
    except requests.HTTPError as err:
        logger.error(f"Failed to fetch stations from WFS: {err}")
        sys.exit(1)

    logger.info(f"Nearest station: {station['name']} (Code: {station['code']}) at {distance:.2f} km")

    # 3. Fetch data for all years
    display_date = datetime.date(datetime.date.today().year, month, day)
    logger.info(f"Fetching data for {display_date:%B %e} across the past 10 years...")
    weather_data = fetch_weather_data(station['code'], month, day)
    if not weather_data["features"]:
        logger.error(f"No data found for station {station['name']} on {month:02d}-{day:02d}")
        sys.exit(1)

    # 4. Calculate and display stats
    fields = {
        "temp_min": "Dry Shelter Min Temperature (°C)",
        "temp_max": "Dry Shelter Max Temperature (°C)",
        "precip_quantity": "Precipitation Quantity (mm)",
        "sun_duration": "Sunshine Duration (min)"
    }

    print(f"\nStats for {display_date:%B %e} (all years) at station {station['name']}:")
    print("-" * 75)
    print(f"{'Parameter':<33} | {'Median':<10} | {'IQR':<10} | {'P(x > 0)':<10}")
    print("-" * 75)

    for field, label in fields.items():
        median, iqr, prob = calculate_stats(weather_data, field)
        if median is not None:
            print(f"{label:<33} | {median:>10.1f} | {iqr:>10.1f} | {prob:>10.0%}")
        else:
            print(f"{label:<33} | {'N/A':>10} | {'N/A':>10} | {'N/A':>10}")


if __name__ == "__main__":
    main()
