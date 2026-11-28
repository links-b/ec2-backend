#!/usr/bin/python3
"""Read production serving data from the isolated release preflight."""

from pathlib import Path

from ec2_readiness import DataReadiness


def main():
    root = Path('/srv/tokyo-serve')
    readiness = DataReadiness(root / 'frames', root / 'map-data', root / 'pedestrian-data', root / 'lighting-data')
    failed = readiness.unavailable()
    if failed:
        raise SystemExit(f"Serving data unavailable: {', '.join(failed)}")
    print('Serving data ready for raster, maps, pedestrian routes and lighting')


if __name__ == '__main__':
    main()
