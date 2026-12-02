"""Render the East Kowloon download clip using the calibration film and homepage positioning scene."""
import argparse
import base64
import io
import json
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import sync_playwright
from rosbags.rosbag1 import Reader
from rosbags.typesys import Stores, get_typestore

from build_positioning_timeline import read_observations

OUTPUT = Path(__file__).resolve().parents[1] / 'assets/previews'
BAG = '2026-08-07-15-45-50_1.bag'
CAMERAS = [f'/hikcamera/image_{i}/compressed' for i in range(7)]
LAYOUT = [(100, 158), (400, 0), (200, 0), (0, 0), (600, 0), (500, 158), (300, 158)]
OFFSET, SECONDS, FPS = 38, 8, 10


def camera_images(bag, start):
    store = get_typestore(Stores.ROS1_NOETIC)
    streams = {topic: [] for topic in CAMERAS}
    with Reader(bag) as reader:
        cameras = [c for c in reader.connections if c.topic in streams]
        for conn, _, raw in reader.messages(connections=cameras, start=int((start - .2) * 1e9),
                                            stop=int((start + SECONDS + .2) * 1e9)):
            msg = store.deserialize_ros1(raw, conn.msgtype)
            t = msg.header.stamp.sec + msg.header.stamp.nanosec * 1e-9
            streams[conn.topic].append((t, msg.data.tobytes()))
    return streams


def scene_data(recording, osm, start):
    with (recording / 'gt/east_kowloon_20260807.txt').open() as file:
        # IE UTCTime, GPS time-of-week, longitude, latitude (1 Hz export).
        rows = np.loadtxt((s for s in file if s[:1].isdigit()), usecols=(0, 2, 4, 3))
    rows = rows[(rows[:, 0] >= math.floor(start) - 16) &
                (rows[:, 0] <= math.ceil(start + SECONDS))]
    assert np.all(np.diff(rows[:, 0]) == 1)
    nav, raw, base = read_observations(recording / '2026_8_7_14_1_59.ubx', rows[0, 1], rows[-1, 1])
    frames = []
    for utc, tow, lon, lat in rows:
        assert base + tow == utc
        sats = nav[int(tow)]
        for sat in sats:
            sat['pseudorange_m'] = raw.get(int(tow), {}).get(sat['id'])
        frames.append(dict(utc=utc, position=[lon, lat], satellites=sats, ranges=[]))

    track = rows[rows[:, 0] >= math.floor(start), 2:]
    center = track.mean(axis=0)
    features = []
    for way in json.loads(osm.read_text())['elements']:
        tags = way.get('tags', {})
        building = 'building' in tags
        if not building and 'highway' not in tags:
            continue
        points = [[p['lon'], p['lat']] for p in way.get('geometry', [])]
        if len(points) < (3 if building else 2):
            continue
        bounds = np.asarray(points)
        if np.any(bounds.max(axis=0) < center - .0033) or np.any(bounds.min(axis=0) > center + .0033):
            continue
        try:
            height = (float(tags['height'].replace('m', '').strip()) if 'height' in tags
                      else 3.3 * float(tags.get('building:levels', 4)))
        except ValueError:
            height = 13.2
        features.append(dict(kind='building' if building else 'road', points=points, height=height))
    assert {f['kind'] for f in features} == {'building', 'road'}
    timeline = dict(frames=frames, playbackStart=int(start - rows[0, 0]), anchors=[], uwb_ids=[])
    return timeline, dict(origin=center.tolist(), features=features)


def capture_scene(url, timeline, city, start, directory):
    # Substitute the two measured scene inputs for this offline export. The page,
    # projection, building extrusion, satellite rendering and camera are the site's own.
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path='/usr/bin/google-chrome', args=['--no-sandbox'])
        page = browser.new_page(viewport={'width': 1100, 'height': 900}, reduced_motion='reduce')
        page.route('**/assets/data/hkstp-map.json', lambda route: route.fulfill(json=city))
        page.route('**/assets/data/positioning-timeline.json', lambda route: route.fulfill(json=timeline))
        page.goto(url)
        canvas = page.locator('#positioning-canvas')
        canvas.scroll_into_view_if_needed()
        page.wait_for_function('!!window.positioningScene')
        page.evaluate('window.positioningScene.stop()')
        canvas.evaluate("(c) => {c.style.width='800px'; c.style.height='450px'}")
        for i in range(SECONDS * FPS):
            epoch = start - timeline['frames'][0]['utc'] + i / FPS
            png = canvas.evaluate('''(c, epoch) => {
                window.positioningScene.render(epoch);
                return c.toDataURL().split(',')[1];
            }''', epoch)
            (directory / f'map-{i:03}.png').write_bytes(base64.b64decode(png))
        browser.close()


def ffmpeg(*args):
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-filter_complex_threads', '1', *map(str, args)], check=True)


def render(recording, run, osm, url):
    config = json.loads((run / 'config/changes.json').read_text())
    start = config['aug07_start_s'] + OFFSET
    assert config['fps'] == FPS and OFFSET + SECONDS <= config['duration_s']
    timeline, city = scene_data(recording, osm, start)
    streams = camera_images(recording / BAG, start)
    with TemporaryDirectory() as temp:
        work = Path(temp)
        capture_scene(url, timeline, city, start, work)
        ffmpeg('-ss', OFFSET, '-i', run / 'videos/aug07_vehicle_lidar_oblique_clean.mp4',
               '-frames:v', SECONDS * FPS, '-vf', 'scale=400:224:flags=lanczos', '-start_number', 0,
               work / 'lidar-%03d.png')
        font = ImageFont.truetype('DejaVuSans.ttf', 10)
        for i in range(SECONDS * FPS):
            t = start + i / FPS
            frame = Image.new('RGB', (800, 544))
            for topic, xy in zip(CAMERAS, LAYOUT):
                stamp, jpeg = min(streams[topic], key=lambda pair: abs(pair[0] - t))
                if abs(stamp - t) > .085:
                    raise ValueError(f'Missing camera sample on {topic} at {t}')
                with Image.open(io.BytesIO(jpeg)) as image:
                    image.draft('RGB', (400, 316))
                    frame.paste(image.resize((200, 158), Image.Resampling.LANCZOS), xy)
            with Image.open(work / f'lidar-{i:03}.png') as fusion:
                frame.paste(fusion, (0, 320))
            with Image.open(work / f'map-{i:03}.png') as scene:
                frame.paste(scene.resize((400, 224), Image.Resampling.LANCZOS), (400, 320))
            ImageDraw.Draw(frame).text((794, 540), '© OpenStreetMap contributors', font=font,
                                       fill='#d7e6ec', stroke_width=1, stroke_fill='#091b29', anchor='rs')
            frame.save(work / f'frame-{i:03}.png')
        infile = ('-framerate', FPS, '-i', work / 'frame-%03d.png')
        name = OUTPUT / 'east-kowloon-multimodal'
        ffmpeg(*infile, '-c:v', 'libx264', '-crf', 24, '-maxrate', '950k', '-bufsize', '1100k',
               '-pix_fmt', 'yuv420p', '-movflags', '+faststart', name.with_suffix('.mp4'))
        ffmpeg(*infile, '-frames:v', 1, '-q:v', 3, name.with_suffix('.jpg'))
        ffmpeg(*infile, '-filter_complex', 'fps=8,scale=640:-2:flags=lanczos,split[a][b];'
               '[a]palettegen[p];[b][p]paletteuse=dither=bayer', '-loop', 0, name.with_suffix('.gif'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('recording', type=Path, help='East Kowloon original bag, UBX and gt/ directory')
    parser.add_argument('run', type=Path, help='Calibration visual_review/20261014_oblique_round_v3')
    parser.add_argument('osm', type=Path, help='IJRR metadata/trajectory_maps/basemap/EastKowloon.json')
    parser.add_argument('--url', default='http://localhost:8080/positioning/')
    args = parser.parse_args()
    render(args.recording, args.run, args.osm, args.url)
