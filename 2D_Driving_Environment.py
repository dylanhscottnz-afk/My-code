"""Offline PolyTrack environment compatible with the original driving AI.
Dual backend: native PolySim or the offline PolyTrack 0.6.2 browser worker.
Browser mode streams the actual game page. Both retain the 150m sensor range.
Run --setup-viewer before training; --setup installs the native bridge if needed.
Set POLYTRACK_PACE_ASSIST=0 to drive without the optional map pace guides.
"""
import atexit
from collections import OrderedDict
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import struct
import tempfile
import sys
import threading
import time
import urllib.request
import zlib
from dataclasses import dataclass, field

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / '.polysim_ai'
REPO = BUILD / 'polysim'
WASM = BUILD / 'polytrack_physics.wasm'
WASM_URL = 'https://raw.githubusercontent.com/StaticQuasar931/Polytrack-0.6.2/Leaderboard-Testing/polytrack_physics.wasm'
WASM_SHA = 'd4ef02676973d41afc34b23b5248f6950b35dc4cc7e3047e3a9c6bd88e4c180e'
BIN = REPO / 'target' / 'release' / ('ai_bridge.exe' if os.name == 'nt' else 'ai_bridge')
MAP_DIR = ROOT / 'PolyTrack_Maps'
DT = 1 / 30
MAX_SPEED_KMH = 200.0
PIXELS_PER_METRE = 10.0
MAX_RAY_METRES = 150.0
RAY_PIXELS_PER_METRE = 400.0 / MAX_RAY_METRES
COLLISION_LIMIT = 300.0
FULL_STEERING_ERROR = 22.5
STEERING_DEADBAND = 0.5
PACE_STEERING_BLEND = 0.8
WIDTH, HEIGHT = 1040, 760

RUST_GEOMETRY = r'''
// BEGIN PYTHON AI GEOMETRY
impl PreparedTrack {
    pub fn ai_start_quaternion(&self) -> [f32; 4] { self.start.quaternion }
    pub fn ai_checkpoint_positions(&self) -> &Vec<Option<[f32; 3]>> { &self.checkpoint_positions }
    pub fn ai_finish_positions(&self) -> &Vec<[f32; 3]> { &self.finish_positions }
    pub fn ai_triangles(&self) -> Vec<[f32; 3]> {
        let assets = crate::data_reader::assets();
        let mut out = Vec::new();
        for b in self.track_bytes.chunks_exact(19) {
            let Some(part) = assets.track_parts.iter().find(|p| p.id == b[0] as u32) else { continue; };
            let x = i32::from_le_bytes(b[1..5].try_into().unwrap()) as f64 * PART_SIZE as f64;
            let y = i32::from_le_bytes(b[5..9].try_into().unwrap()) as f64 * PART_SIZE as f64;
            let z = i32::from_le_bytes(b[9..13].try_into().unwrap()) as f64 * PART_SIZE as f64;
            let q = super::types::FACE_ROTATION_QUATS[b[14] as usize][b[13] as usize];
            for v in part.vertices.chunks_exact(9) {
                for p in v.chunks_exact(3) {
                    let t = apply_quaternion([p[0] as f64, p[1] as f64, p[2] as f64], q);
                    out.push([(t[0]+x) as f32, (t[1]+y) as f32, (t[2]+z) as f32]);
                }
            }
        }
        out
    }
}
// END PYTHON AI GEOMETRY
'''

RUST_BRIDGE = r'''
use std::io::{self, BufRead, Write};
use anyhow::{Result, anyhow};
use serde_json::{Value, json};
use polysim::{physics::{PolyTrackPhysics, create_engine}, simulation::{CarState, PlayerController, PreparedTrack, SimulationWorker}};

fn state(s: &CarState, impulse: f32, airborne_ticks: u32, trailing_air: u32) -> Value {
    json!({"position":s.position,"quaternion":s.quaternion,"speed_kmh":s.speed_kmh,
        "frames":s.frames,"checkpoint":s.next_checkpoint_index,"next":s.next_checkpoint_position,
        "finished":s.finish_frames,"impulse":impulse,"grounded":s.wheel_contacts.iter().any(|w|w.is_some()),
        "airborne_ticks":airborne_ticks,"trailing_air":trailing_air})
}
fn id(v: &Value) -> Result<u32> { Ok(u32::try_from(v.as_u64().ok_or_else(||anyhow!("invalid car ID"))?)?) }
fn emit(v: Value) -> Result<()> { let mut w=io::stdout().lock(); writeln!(w,"{}",v)?; w.flush()?; Ok(()) }
fn command(worker: &mut SimulationWorker, v: &Value) -> Result<Value> {
    match v["op"].as_str().unwrap_or("") {
        "spawn" => { let i=id(&v["id"])?; worker.create_car(i)?; let s=worker.update_car(i)?; Ok(state(&s,0.0,0,0)) },
        "delete" => { for i in v["ids"].as_array().ok_or_else(||anyhow!("missing ids"))? {worker.delete_car(id(i)?)?;} Ok(json!(true)) },
        "step" => {
            let n=v["ticks"].as_u64().unwrap_or(1).clamp(1,1000) as u32;
            let mut rows=Vec::new();
            for c in v["cars"].as_array().ok_or_else(||anyhow!("missing cars"))? {
                let i=id(&c["id"])?;
                worker.set_car_controls(i, PlayerController {up:c["up"].as_bool().unwrap_or(false),down:c["down"].as_bool().unwrap_or(false),left:c["left"].as_bool().unwrap_or(false),right:c["right"].as_bool().unwrap_or(false),reset:false})?;
                let mut max_impulse=0.0f32; let mut airborne=0u32; let mut trailing=0u32;
                let mut s=worker.update_car(i)?;
                for j in 0..n {
                    if j>0 {s=worker.update_car(i)?;}
                    for &x in s.collision_impulses.as_slice() {max_impulse=max_impulse.max(x.abs());}
                    if s.wheel_contacts.iter().all(|w|w.is_none()) {airborne+=1; trailing+=1;} else {trailing=0;}
                    if s.finish_frames.is_some() {break;}
                }
                rows.push(json!({"id":i,"state":state(&s,max_impulse,airborne,trailing)}));
            }
            Ok(json!(rows))
        },
        _ => Err(anyhow!("unknown command"))
    }
}
fn run() -> Result<()> {
    let args: Vec<String>=std::env::args().collect();
    let track=std::fs::read_to_string(args.get(2).ok_or_else(||anyhow!("missing track"))?)?;
    let prepared=PreparedTrack::from_export_string(track.trim())?;
    let mut meta=json!({"start":prepared.start_position(),"quaternion":prepared.ai_start_quaternion(),"checkpoints":prepared.max_checkpoint(),"checkpoint_positions":prepared.ai_checkpoint_positions(),"finish_positions":prepared.ai_finish_positions()});
    if !args.iter().any(|a|a=="--no-geometry") { meta["vertices"]=json!(prepared.ai_triangles()); }
    if args.iter().any(|a|a=="--geometry-only") { emit(json!({"ok":meta}))?; return Ok(()); }
    let engine=create_engine();
    let (physics,_)=PolyTrackPhysics::from_file(&engine,args.get(1).ok_or_else(||anyhow!("missing wasm"))?.as_str())?;
    let mut worker=SimulationWorker::new(physics,prepared)?; worker.init()?;
    emit(json!({"ok":meta}))?;
    for line in io::stdin().lock().lines() {
        let line=line?;
        let result=serde_json::from_str::<Value>(&line).map_err(anyhow::Error::from).and_then(|v|command(&mut worker,&v));
        match result {Ok(value)=>emit(json!({"ok":value}))?,Err(e)=>emit(json!({"error":format!("{e:#}")}))?};
    }
    Ok(())
}
fn main(){if let Err(e)=run(){let _=emit(json!({"error":format!("{e:#}")})); std::process::exit(1);}}
'''


def _valid_wasm(path):
    return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == WASM_SHA


def Setup(wasm_path=None):
    BUILD.mkdir(exist_ok=True)
    MAP_DIR.mkdir(exist_ok=True)
    cargo = shutil.which('cargo') or str(Path.home() / '.cargo' / 'bin' / ('cargo.exe' if os.name == 'nt' else 'cargo'))
    if not Path(cargo).is_file():
        raise RuntimeError('Install Rust using rustup and reopen Terminal before running --setup.')
    if not (REPO / 'Cargo.toml').is_file():
        subprocess.run(['git', 'clone', 'https://github.com/SpideyZac/polysim.git', str(REPO)], check=True)
    candidates = [Path(wasm_path).expanduser()] if wasm_path else [ROOT / 'polytrack_physics.wasm', WASM]
    for p in candidates:
        if _valid_wasm(p):
            if p.resolve() != WASM.resolve():
                shutil.copyfile(p, WASM)
            break
    if not _valid_wasm(WASM) and not wasm_path:
        print('Downloading the SHA-256-verified PolyTrack 0.6.2 physics binary...', flush=True)
        try:
            with urllib.request.urlopen(WASM_URL, timeout=30) as response:
                data = response.read(4 * 1024 * 1024)
            if hashlib.sha256(data).hexdigest() != WASM_SHA:
                raise RuntimeError('Physics binary checksum mismatch')
            WASM.write_bytes(data)
        except Exception as exc:
            print('Automatic WASM download failed:', exc, file=sys.stderr)
    if not _valid_wasm(WASM):
        raise RuntimeError('Missing PolyTrack 0.6.2 WASM. Put the original polytrack_physics.wasm beside this script or run --setup --wasm /path/to/file. Required SHA-256: ' + WASM_SHA)
    p = REPO / 'src' / 'simulation' / 'prepared.rs'
    source = p.read_text(encoding='utf-8')
    marker = '// BEGIN PYTHON AI GEOMETRY'
    if marker in source:
        source = source.split(marker)[0]
    p.write_text(source + '\n' + RUST_GEOMETRY, encoding='utf-8')
    cargo_toml = REPO / 'Cargo.toml'
    manifest = cargo_toml.read_text(encoding='utf-8')
    if not re.search(r'^serde_json\s*=', manifest, re.M):
        manifest = manifest.replace('[dependencies]', '[dependencies]\nserde_json = "1"', 1)
        cargo_toml.write_text(manifest, encoding='utf-8')
    target = REPO / 'src' / 'bin' / 'ai_bridge.rs'
    target.parent.mkdir(exist_ok=True)
    target.write_text(RUST_BRIDGE, encoding='utf-8')
    build_env=os.environ.copy()
    for key,value in {'CARGO_BUILD_JOBS':'1','CARGO_PROFILE_RELEASE_LTO':'false','CARGO_PROFILE_RELEASE_CODEGEN_UNITS':'16','CARGO_PROFILE_RELEASE_OPT_LEVEL':'1'}.items():
        build_env.setdefault(key,value)
    build_env.setdefault('RUSTFLAGS', '-C target-cpu=generic')
    subprocess.run([cargo, 'build', '--release', '--bin', 'ai_bridge'], cwd=REPO, check=True, env=build_env)
    default = MAP_DIR / 'map1.txt'
    if not default.exists():
        bench = (REPO / 'benches' / 'sim.rs').read_text(encoding='utf-8')
        match = re.search(r'const TRACK\s*:\s*&str\s*=\s*"(PolyTrack[^"]+)"', bench)
        if not match:
            raise RuntimeError('Could not find the upstream benchmark map; export a PolyTrack track into ' + str(default))
        default.write_text(match.group(1) + '\n', encoding='utf-8')
    print('PolySim bridge installed. Maps: ' + str(MAP_DIR))


class Bridge:
    def __init__(self, map_file, include_geometry=True):
        if not BIN.is_file() or not _valid_wasm(WASM):
            raise RuntimeError('Run 2D_Driving_Environment.py --setup first.')
        args = [str(BIN), str(WASM), str(map_file)]
        if not include_geometry:
            args.append('--no-geometry')
        self.process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        try:
            self.meta = self._read()
            if not include_geometry:
                self.meta.pop('vertices', None)
        except BaseException:
            self.close()
            raise

    def _read(self):
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError('PolySim bridge exited: ' + str(self.process.poll()))
        value = json.loads(line)
        if 'error' in value:
            raise RuntimeError('PolySim: ' + value['error'])
        return value['ok']

    def call(self, op, **data):
        self.process.stdin.write(json.dumps(dict(op=op, **data), allow_nan=False) + '\n')
        self.process.stdin.flush()
        return self._read()

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.process.stdout:
            self.process.stdout.close()


def _clamp(value, lo, hi):
    return max(lo, min(hi, value))


def _angle_difference(a, b):
    return (a - b + 180) % 360 - 180


def _rotate(v, q):
    x, y, z, w = q
    n = x*x + y*y + z*z + w*w
    if n < 1e-18:
        raise ValueError('Invalid car orientation')
    a, b, c = v
    tx, ty, tz = 2*(y*c-z*b), 2*(z*a-x*c), 2*(x*b-y*a)
    return (a+(w*tx+y*tz-z*ty)/n, b+(w*ty+z*tx-x*tz)/n, c+(w*tz+x*ty-y*tx)/n)


class TrackGeometry:
    def __init__(self, vertices):
        import numpy as np
        import trimesh
        self.vertices = np.asarray(vertices, dtype=float).reshape(-1, 3)
        if len(self.vertices) < 3 or len(self.vertices) % 3:
            raise ValueError('Missing or invalid collision triangles')
        self.triangles = self.vertices.reshape(-1, 3, 3)
        self.mesh = trimesh.Trimesh(vertices=self.vertices, faces=np.arange(len(self.vertices)).reshape(-1, 3), process=False)
        self.intersector = None
        self.ray_backend = "R-tree"
        try:
            from trimesh.ray.ray_pyembree import RayMeshIntersector
            self.intersector = RayMeshIntersector(self.mesh)
            self.ray_backend = "Embree (fast)"
        except ImportError:
            try:
                self._triangle_tree = self.mesh.triangles_tree
            except ImportError as e:
                raise RuntimeError('Install raycast dependency: python3 -m pip install embreex or rtree') from e
            self._edge1 = self.triangles[:, 1] - self.triangles[:, 0]
            self._edge2 = self.triangles[:, 2] - self.triangles[:, 0]
        self.minimum = self.vertices.min(axis=0)
        self.maximum = self.vertices.max(axis=0)
        self._ray_cache = {}
        self._floor_steps = np.arange(1., MAX_RAY_METRES+.1, 1.5)
        angles = np.deg2rad([-45.,0.,45.])
        self._ray_cos = np.cos(angles)[None,:,None]
        self._ray_sin = np.sin(angles)[None,:,None]

    def distances(self, origins, directions, limit):
        import numpy as np
        origins = np.asarray(origins, dtype=float).reshape(-1, 3)
        directions = np.asarray(directions, dtype=float).reshape(-1, 3)
        result = np.full(len(origins), np.inf)
        if not len(origins):
            return result
        if self.intersector is not None:
            points, indexes, _ = self.intersector.intersects_location(origins, directions, multiple_hits=False)
            result[indexes] = np.linalg.norm(points - origins[indexes], axis=1)
            result[result > limit] = np.inf
            return result

        # A floor probe only needs the first four metres below the car. Bounding
        # that segment avoids testing every road layer underneath a tall track.
        ends = origins + directions * limit
        bounds = np.concatenate((np.minimum(origins, ends) - 1e-7,
                                 np.maximum(origins, ends) + 1e-7), axis=1)
        candidates = [list(self._triangle_tree.intersection(box)) for box in bounds]
        rays = np.repeat(np.arange(len(origins)), [len(parts) for parts in candidates])
        if not len(rays):
            return result
        triangles = np.fromiter((i for parts in candidates for i in parts), dtype=np.intp, count=len(rays))
        direction = directions[rays]
        edge1, edge2 = self._edge1[triangles], self._edge2[triangles]
        cross = np.cross(direction, edge2)
        determinant = np.einsum('ij,ij->i', edge1, cross)
        valid = np.abs(determinant) > 1e-12
        inverse = np.divide(1.0, determinant, out=np.zeros_like(determinant), where=valid)
        relative = origins[rays] - self.triangles[triangles, 0]
        u = np.einsum('ij,ij->i', relative, cross) * inverse
        cross = np.cross(relative, edge1)
        v = np.einsum('ij,ij->i', direction, cross) * inverse
        distance = np.einsum('ij,ij->i', edge2, cross) * inverse
        hits = valid & (u >= -1e-9) & (v >= -1e-9) & (u + v <= 1 + 1e-9)
        hits &= (distance >= -1e-6) & (distance <= limit)
        np.minimum.at(result, rays[hits], np.maximum(0.0, distance[hits]))
        return result

    def sensors(self, cars, forward_sign):
        import numpy as np
        if not cars:
            return []
        # Reuse only exact poses, both among clones and between adjacent updates.
        keys = [(forward_sign, *c.position, *c.quaternion) for c in cars]
        cache = getattr(self, '_ray_cache', {})
        current = dict.fromkeys(keys)
        misses = []
        for k in current:
            if k in cache:
                current[k] = cache[k]
            else:
                misses.append(k)
        if misses:
            current.update(zip(misses, self._cast(misses, forward_sign)))
        self._ray_cache = current
        return [list(current[k]) for k in keys]

    def _cast(self, misses, forward_sign):
        import numpy as np
        poses = np.asarray(misses, dtype=float)[:,1:]
        xyz, q = poses[:, :3], poses[:, 3:]
        q = q / np.maximum(np.linalg.norm(q, axis=1, keepdims=True), 1e-12)
        v, w = q[:, :3], q[:, 3:]
        def rotate(axis):
            t = 2 * np.cross(v, axis)
            return axis + w*t + np.cross(v, t)
        up = rotate(np.array([0.,1.,0.]))
        forward = rotate(np.array([0.,0.,float(forward_sign)]))
        right = np.cross(forward, up)
        origins = np.repeat(xyz + up*.25, 3, axis=0)
        directions = (forward[:,None,:]*self._ray_cos + right[:,None,:]*self._ray_sin).reshape(-1,3)
        ups = np.repeat(up, 3, axis=0)
        wall = np.minimum(self.distances(origins, directions, MAX_RAY_METRES), MAX_RAY_METRES)
        steps = self._floor_steps
        edge = np.full(len(origins), MAX_RAY_METRES)
        # Preserve the original 1.5m sampling resolution, but stop probing a ray
        # once an edge has been found or the next probe is farther than its wall.
        active = np.arange(len(origins))
        batch_size = 16 if getattr(self, 'intersector', None) is not None else 5
        for start in range(0, len(steps), batch_size):
            batch = steps[start:start+batch_size]
            active = active[wall[active] > batch[0]]
            if not len(active):
                break
            # Limit temporary ray batches to avoid huge fallback R-tree queries.
            survivors = []
            for offset in range(0,len(active),192):
                ids = active[offset:offset+192]
                ray = origins[ids,None,:]+directions[ids,None,:]*batch[None,:,None]
                lift = ups[ids,None,:]
                probes = (ray+lift*1.5).reshape(-1,3)
                down = np.broadcast_to(-lift,ray.shape).reshape(-1,3)
                floor = self.distances(probes, down, 4.0).reshape(len(ids),-1)
                missing = floor > 4.0
                found = missing.any(axis=1)
                edge[ids[found]] = batch[missing[found].argmax(axis=1)]
                survivors.append(ids[~found])
            active = np.concatenate(survivors)
        return np.clip(np.minimum(wall,edge)*RAY_PIXELS_PER_METRE, 0, 400).reshape(-1,3).tolist()


_TRACK_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
_TRACK_DIGITS = {c: i for i, c in enumerate(_TRACK_ALPHABET)}
_CHECKPOINT_ROADS = {52: (0,), 65: (8, 9), 75: (25,), 77: (25, 25)}
_START_BLOCKS = {5, 91, 92, 93}
# Local +X in world block coordinates, by face and quarter-turn.
_BLOCK_RIGHT = (
    ((1, 0, 0), (0, 0, -1), (-1, 0, 0), (0, 0, 1)),
    ((-1, 0, 0), (0, 0, 1), (1, 0, 0), (0, 0, -1)),
    ((0, -1, 0), (0, 0, -1), (0, 1, 0), (0, 0, 1)),
    ((0, 1, 0), (0, 0, 1), (0, -1, 0), (0, 0, -1)),
    ((1, 0, 0), (0, 1, 0), (-1, 0, 0), (0, -1, 0)),
    ((1, 0, 0), (0, 1, 0), (-1, 0, 0), (0, -1, 0)),
)


def _track_encode(data):
    result = []
    value = count = 0
    for b in data:
        value |= b << count
        count += 8
        while count >= 6:
            n = value & 63
            width = 5 if n & 30 == 30 else 6
            result.append(_TRACK_ALPHABET[n & ((1 << width) - 1)])
            value >>= width
            count -= width
    if count:
        result.append(_TRACK_ALPHABET[value])
    return ''.join(result)


def _track_decode(code):
    result = bytearray()
    value = count = 0
    for c in code:
        n = _TRACK_DIGITS[c]
        value |= n << count
        count += 5 if n & 30 == 30 else 6
        if count >= 8:
            result.append(value & 255)
            value >>= 8
            count -= 8
    return result


def _track_inflate(data):
    decoder = zlib.decompressobj()
    result = decoder.decompress(data, 16 * 1024 * 1024)
    if not decoder.eof:
        raise ValueError('Track is truncated or exceeds 16 MiB')
    return result


def _remove_track_checkpoints(code):
    """Replace gates with matching road tiles, keeping only private scoring landmarks."""
    code = ''.join(code.split())
    legacy = code.startswith('PolyTrack14')
    if not legacy and not code.startswith('PolyTrack2'):
        raise ValueError('Use a PolyTrack 0.6.x export code.')
    packed = _track_inflate(_track_decode(code[code.index('4p', 10):])).decode('ascii')
    raw = _track_inflate(_track_decode(packed))
    metadata_end = 2 + raw[0] + raw[1 + raw[0]]
    if not legacy:
        flag = raw[metadata_end]
        if flag not in (0, 1):
            raise ValueError('Invalid track metadata')
        metadata_end += 1 + 4 * flag
    track = raw[metadata_end:]
    if len(track) < 15:
        raise ValueError('Missing track tiles')
    origin = struct.unpack_from('<iii', track, 2)
    widths = tuple((track[14] >> bit) & 3 for bit in (0, 2, 4))
    xyz_size = sum(widths)
    coord_ends = (0, widths[0], sum(widths[:2]), xyz_size)
    attr_size = 3 if legacy else 2
    pieces, landmarks = {}, {}
    pos = 15
    while pos < len(track):
        if pos + 5 > len(track):
            raise ValueError('Truncated track tile group')
        tile, count = struct.unpack_from('<BI', track, pos)
        pos += 5
        extra = 2 if tile in _CHECKPOINT_ROADS else 4 if tile in _START_BLOCKS else 0
        stride = xyz_size + attr_size + extra
        if count > (len(track) - pos) // stride:
            raise ValueError('Truncated track tiles')
        for _ in range(count):
            coords = tuple(origin[i] + int.from_bytes(
                track[pos + coord_ends[i]:pos + coord_ends[i+1]], 'little') for i in range(3))
            attrs = track[pos + xyz_size:pos + stride]
            pos += stride
            if tile not in _CHECKPOINT_ROADS:
                pieces.setdefault(tile, []).append((coords, attrs))
                continue
            rotation = attrs[0] if legacy else attrs[0] & 3
            face = attrs[1] if legacy else attrs[0] >> 2 & 7
            right = _BLOCK_RIGHT[face][rotation]
            order = int.from_bytes(attrs[-2:], 'little')
            roads = _CHECKPOINT_ROADS[tile]
            for i, road in enumerate(roads):
                location = tuple(x + 4*i*direction for x, direction in zip(coords, right))
                pieces.setdefault(road, []).append((location, attrs[:attr_size]))
            center = tuple(5*(x + (len(roads)-1)*2*direction) for x, direction in zip(coords, right))
            landmarks.setdefault(order, []).append((center, 14.0 if len(roads) == 2 else 7.0))
    if not landmarks and all(widths):
        return code, ()
    starts = tuple(min(p[i] for group in pieces.values() for p, _ in group) for i in range(3))
    spans = tuple(max(p[i] - starts[i] for group in pieces.values() for p, _ in group) for i in range(3))
    widths = tuple(max(1, (n.bit_length() + 7) // 8) for n in spans)
    if any(n > 3 for n in widths):
        raise ValueError('Track is too large after removing checkpoints')
    rebuilt = bytearray(track[:2]) + struct.pack('<iii', *starts)
    rebuilt.append(sum(n << (2 * i) for i, n in enumerate(widths)))
    for tile, group in pieces.items():
        rebuilt.extend(struct.pack('<BI', tile, len(group)))
        for position, attrs in group:
            for a, start, width in zip(position, starts, widths):
                rebuilt.extend((a - start).to_bytes(width, 'little'))
            rebuilt.extend(attrs)
    inner = _track_encode(zlib.compress(raw[:metadata_end]+rebuilt, 9)).encode('ascii')
    clean = code[:10] + _track_encode(zlib.compress(inner, 9))
    return clean, tuple(tuple(landmarks[n]) for n in sorted(landmarks))


class PaceGuide:
    """Optional braking speeds and a lookahead line for a known track section."""

    MAX_DISTANCE = 9.0

    def __init__(self, points):
        self.segments = []
        self.bounds = []
        self.length = 0.0
        margin = self.MAX_DISTANCE
        for (x, y, z, speed), (nx, ny, nz, next_speed) in zip(points, points[1:]):
            length = math.hypot(nx - x, nz - z)
            if not length:
                raise ValueError("Consecutive pace points must differ horizontally")
            self.segments.append((self.length, length, x, y, z, (nx-x)/length, (nz-z)/length,
                                  (ny-y)/length, speed, (next_speed-speed)/length))
            self.bounds.append((min(x, nx) - margin, max(x, nx) + margin,
                                min(z, nz) - margin, max(z, nz) + margin))
            self.length += length

    def sample(self, position, speed):
        x, y, z = position
        nearest = None
        for segment, (min_x, max_x, min_z, max_z) in zip(self.segments, self.bounds):
            if not (min_x <= x <= max_x and min_z <= z <= max_z):
                continue
            at, length, sx, sy, sz, dx, dz, dy, limit, slope = segment
            offset = _clamp((x-sx)*dx + (z-sz)*dz, 0.0, length)
            distance = math.dist(position, (sx+dx*offset, sy+dy*offset, sz+dz*offset))
            if nearest is None or distance < nearest[0]:
                nearest = distance, at+offset, limit+slope*offset
        if nearest is None:
            return None, None
        distance, station, limit = nearest
        if distance > self.MAX_DISTANCE or not 0.01 <= station <= self.length-0.01:
            return None, None
        lookahead = _clamp(3.0 + speed*42.0, 4.0, 17.0)
        aim = min(self.length, station+lookahead)
        for at, length, sx, _, sz, dx, dz, _, _, _ in self.segments:
            if aim <= at+length+1e-6:
                ahead = aim-at
                heading = math.degrees(math.atan2(sx+dx*ahead-x, z-sz-dz*ahead)) % 360.0
                return heading, limit / MAX_SPEED_KMH
        return None, None


class RoadGuide:
    """Optional centerline in world metres for a section of the matching track."""

    def __init__(self, points, pace=None, extra_progress=None):
        self.segments = []
        self.pace = pace
        self.extra_progress = extra_progress
        travelled = 0.0
        for (x, y, z), (nx, ny, nz) in zip(points, points[1:]):
            length = math.hypot(nx - x, nz - z)
            if not length:
                raise ValueError("Consecutive guide points must differ horizontally")
            dx, dz = (nx - x) / length, (nz - z) / length
            self.segments.append((x, y, z, dx, dz, (ny - y) / length, length, travelled))
            travelled += length
        self.length = travelled

    @classmethod
    def load(cls, map_file):
        path = map_file.with_suffix(".guide.json")
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data["track_sha256"] != hashlib.sha256(map_file.read_bytes().strip()).hexdigest():
                raise ValueError("guide matches a different version of this track")
            points = [tuple(float(n) for n in row) for row in data.get("points", [])]
            pace = [tuple(float(n) for n in row) for row in data.get("pace_points", [])]
            if points and (len(points) < 2 or any(len(p) != 3 or not all(map(math.isfinite, p)) for p in points)):
                raise ValueError("expected at least two finite XYZ points")
            if pace and (len(pace) < 2 or any(len(p) != 4 or not all(map(math.isfinite, p))
                                            or not 0 < p[3] <= MAX_SPEED_KMH for p in pace)):
                raise ValueError("expected at least two XYZ points with positive speeds in km/h")
            extra = None
            if "progress_detour" in data:
                section = data["progress_detour"]
                after = section["after_landmarks"]
                detour = [tuple(float(n) for n in row) for row in section["points"]]
                if type(after) is not int or after < 0 or not detour or any(
                    len(p) != 4 or not all(map(math.isfinite, p)) or not 0 < p[3] <= 30 for p in detour
                ):
                    raise ValueError("expected a landmark index and finite XYZ points with positive radii")
                extra = after, tuple(((p[:3], p[3]),) for p in detour)
            return cls(points, PaceGuide(pace) if pace else None, extra)
        except (OSError, TypeError, KeyError, ValueError, OverflowError) as exc:
            print(f"Ignoring {path.name}: {exc}", file=sys.stderr, flush=True)
            return None

    def sample(self, position, heading):
        x, y, z = position
        nearest = None
        for sx, sy, sz, dx, dz, slope, length, travelled in self.segments:
            vx, vz = x - sx, z - sz
            local = vx * dx + vz * dz
            projected = _clamp(local, 0.0, length)
            offset = -dz * vx + dx * vz
            vertical = y - (sy + projected * slope)
            distance = math.hypot(offset, local - projected)
            if distance > 12 or abs(vertical) > 3:
                continue
            rank = math.hypot(distance, vertical)
            if nearest is None or rank < nearest[0]:
                nearest = rank, travelled + projected, offset, math.degrees(math.atan2(dx, -dz))
        if nearest is None:
            return None, None, 0.0
        _, at, offset, road_heading = nearest
        strength = _clamp(min(at, self.length - at) / 6.0, 0.0, 1.0)
        return _angle_difference(road_heading, heading), offset, strength


@dataclass
class Car:
    car_id: object
    native_id: int
    position: list
    quaternion: list
    speed: float = 0.0
    angle: float = 0.0
    target_speed: float = 0.0
    target_angle: float = 0.0
    rays: list = field(default_factory=lambda: [0.0, 0.0, 0.0])
    elapsed: float = 0.0
    distance: float = 0.0
    progress: float = 0.0
    best_progress: float = 0.0
    laps: int = 0
    best_lap_time: object = None
    crashed: bool = False
    termination_reason: str = ''
    finished: bool = False
    air: float = 0.0
    landmark_index: int = 0
    progress_target: tuple = ()
    segment_initial: float = 0.0
    passed_distance: float = 0.0
    last_frames: int = 0
    steering_direction: int = 0
    steering_balance: float = 0.0
    pace: tuple = (None, None)


VIEWER_PORT = int(os.environ.get('POLYTRACK_PORT', '8080'))
VIEWER_REALTIME = os.environ.get('POLYTRACK_REALTIME') == '1'
VIEWER_JS = BUILD / 'three-0.160.0.module.js'
THREE_URL = 'https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js'


def Setup_Viewer():
    BUILD.mkdir(exist_ok=True)
    if not VIEWER_JS.is_file() or VIEWER_JS.stat().st_size < 100000:
        print('Downloading Three.js 0.160.0...', flush=True)
        with urllib.request.urlopen(THREE_URL, timeout=60) as response:
            data = response.read(5 * 1024 * 1024)
        if len(data) < 100000 or b'WebGLRenderer' not in data:
            raise RuntimeError('Invalid Three.js download')
        tmp = VIEWER_JS.with_suffix('.tmp')
        tmp.write_bytes(data)
        tmp.replace(VIEWER_JS)
    print('3D viewer ready.', flush=True)


def Viewer_URL(port=VIEWER_PORT):
    name = os.environ.get('CODESPACE_NAME')
    domain = os.environ.get('GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN', 'app.github.dev')
    return f'https://{name}-{port}.{domain}/' if name else f'http://localhost:{port}/'


class LiveViewer:
    def __init__(self, port=VIEWER_PORT):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from socket import IPPROTO_TCP, TCP_NODELAY
        from urllib.parse import urlsplit, parse_qs
        Setup_Viewer()
        self.js = VIEWER_JS.read_bytes()
        self.html = VIEWER_HTML.encode('utf-8')
        self.snapshot = b'{"version":0,"map":1,"running":false,"cars":[],"forward":1,"rayScale":10}'
        self.tracks = OrderedDict()
        self.geometry = None
        self.version = 0
        self.next_version = 1
        self.state_lock = threading.Condition()
        self.sequence = 0
        self.closed = False
        self.last_publish = 0.0
        viewer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def setup(self):
                super().setup()
                self.connection.setsockopt(IPPROTO_TCP, TCP_NODELAY, 1)
                self.connection.settimeout(8)

            def do_GET(self):
                u = urlsplit(self.path)
                if u.path == '/':
                    payload, kind = viewer.html, 'text/html; charset=utf-8'
                elif u.path == '/three.module.js':
                    payload, kind = viewer.js, 'text/javascript; charset=utf-8'
                elif u.path == '/stream':
                    self.send_response(200)
                    self.send_header('Content-Type','text/event-stream')
                    self.send_header('Cache-Control','no-cache, no-transform')
                    self.send_header('X-Accel-Buffering','no')
                    self.send_header('Connection','close')
                    self.end_headers()
                    self.close_connection = True
                    last = -1
                    try:
                        while not viewer.closed:
                            with viewer.state_lock:
                                viewer.state_lock.wait_for(lambda: viewer.closed or viewer.sequence != last, timeout=2)
                                if viewer.closed: break
                                seq, data = viewer.sequence, viewer.snapshot
                            packet = b'event: heartbeat\ndata: {}\n\n' if seq == last else b'data: '+data+b'\n\n'
                            self.wfile.write(packet)
                            self.wfile.flush()
                            last = seq
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    return
                elif u.path == '/state':
                    with viewer.state_lock:
                        payload = viewer.snapshot
                    kind = 'application/json'
                elif u.path == '/track':
                    version = parse_qs(u.query).get('version', [''])[0]
                    with viewer.state_lock:
                        entry = viewer.tracks.get(version)
                    if entry is None:
                        self.send_error(404)
                        return
                    _, payload = entry
                    kind = 'application/octet-stream'
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', kind)
                self.send_header('Content-Length', str(len(payload)))
                self.send_header('Cache-Control', 'public, max-age=86400' if u.path == '/three.module.js' else 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(('0.0.0.0', port), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name='PolyTrack3D')
        self.thread.start()
        print(f'3D viewer listening on http://localhost:{self.port}/', flush=True)
        print('OPEN 3D WINDOW: ' + Viewer_URL(self.port), flush=True)

    def publish(self, env, caption='', running=True):
        now = time.perf_counter()
        if running and self.geometry is env.geometry and now-self.last_publish < .045:
            return
        self.last_publish = now
        with env.lock:
            g = env.geometry
            if self.geometry is not g:
                self.geometry = g
                self.version = 0
                if g is not None:
                    with self.state_lock:
                        for version, (geometry, _) in self.tracks.items():
                            if geometry is g:
                                self.tracks.move_to_end(version)
                                self.version = int(version)
                                break
                    if not self.version:
                        data = g.vertices.astype('<f4', copy=False).tobytes()
                        self.version = self.next_version
                        self.next_version += 1
                        with self.state_lock:
                            self.tracks[str(self.version)] = g, data
                            if len(self.tracks) > 5:
                                self.tracks.popitem(last=False)
            cars = list(env.cars.values())
            active = [c for c in cars if not c.crashed]
            leader = max(active or cars, key=lambda c: c.progress, default=None)
            snapshot = dict(version=self.version if g is not None else 0, map=env.map_number,
                            running=running, caption=str(caption), forward=env.forward_sign,
                            rayScale=RAY_PIXELS_PER_METRE, leader=leader.native_id if leader else None,
                            generation=env.generation, simHz=round(env.sim_hz,1), simTime=round(max((c.elapsed for c in cars),default=0),3),
                            cars=[dict(id=c.native_id, name=str(c.car_id), p=[round(x,3) for x in c.position], q=[round(x,5) for x in c.quaternion],
                                       r=[round(x,1) for x in c.rays], speed=round(c.speed * MAX_SPEED_KMH, 1),
                                       crashed=c.crashed, finished=c.finished) for c in cars])
            payload = json.dumps(snapshot, separators=(',', ':'), allow_nan=False).encode('utf-8')
            with self.state_lock:
                self.snapshot = payload
                self.sequence += 1
                self.state_lock.notify_all()

    def close(self):
        with self.state_lock:
            self.closed = True
            self.state_lock.notify_all()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


VIEWER_HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><title>PolyTrack AI · 3D live</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#101827;color:#eef4ff;font:14px system-ui,sans-serif;overflow:hidden}canvas{display:block;touch-action:none}#panel{position:fixed;top:12px;left:12px;right:12px;display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:13px 15px;border:1px solid #ffffff28;border-radius:14px;background:#0c1726e8;z-index:2}strong{font-size:17px;letter-spacing:.04em}#stats{color:#a8c6e4}button,select{font:inherit;padding:8px 10px;color:#f2f7ff;background:#23374d;border:1px solid #637b96;border-radius:7px}button{cursor:pointer}#hint{position:fixed;bottom:12px;left:12px;right:12px;color:#dcecff;background:#0c1726dd;padding:9px 13px;border-radius:9px;pointer-events:none}#status{color:#fbc774}#speed{font-size:16px;font-weight:bold;color:#70ebc2}#caption{max-width:100%;overflow-wrap:anywhere}#error{position:fixed;top:40%;left:10%;right:10%;background:#19283e;padding:22px;border-radius:12px;z-index:3;display:none}
</style></head><body><div id="panel"><strong>POLYTRACK AI / 3D</strong><span id="stats">Waiting for simulation</span><span id="speed"></span><span id="perf"></span><button id="quality">Quality: Fast</button><button id="overview">Overview</button><button id="chase">Chase camera</button><select id="target" aria-label="Choose car"><option value="leader">Leading car</option></select><button id="rays">Raycasts: off</button><span id="status">Connecting…</span><span id="caption"></span></div><div id="hint">Drag to orbit · scroll or pinch to zoom · choose Chase camera to follow a car. Gray cars have stopped; green cars finished.</div><div id="error"></div>
<script type="module">
const $=id=>document.getElementById(id);const showError=e=>{$('error').style.display='block';$('error').textContent=String(e)};
try {
const T=await import('./three.module.js');
const renderer=new T.WebGLRenderer({antialias:false,powerPreference:"high-performance"});renderer.outputColorSpace=T.SRGBColorSpace;renderer.setClearColor(0x99bddb);document.body.prepend(renderer.domElement);
const scene=new T.Scene();scene.background=new T.Color(0x99bddb);const camera=new T.PerspectiveCamera(55,innerWidth/innerHeight,0.1,10000);camera.position.set(45,45,45);const hemi=new T.HemisphereLight(0xffffff,0x465262,2.1);scene.add(hemi);const sun=new T.DirectionalLight(0xfff3da,2.2);sun.position.set(80,130,45);scene.add(sun);
const tracks=new Map();let track=null,ground=null,grid=null,version=-1,wanted=-1,loading=false,state=null,mode='overview',showRays=false,range=75,az=0.7,el=0.65,center=new T.Vector3(),focus=new T.Vector3(),radius=70,first=true;
const carParts=[];let capacity=0;const box=(w,h,d)=>new T.BoxGeometry(w,h,d);
// Three low-poly instances per vehicle instead of eleven detailed parts.
const wheelPos=[],wheelNorm=[];for(const x of [-.84,.84])for(const z of [-1.02,1.02]){const indexed=new T.CylinderGeometry(.33,.33,.29,8);const g=indexed.toNonIndexed();g.rotateZ(Math.PI/2);g.translate(x,-.15,z);wheelPos.push(...g.attributes.position.array);wheelNorm.push(...g.attributes.normal.array);g.dispose();indexed.dispose();}const wheels=new T.BufferGeometry();wheels.setAttribute('position',new T.Float32BufferAttribute(wheelPos,3));wheels.setAttribute('normal',new T.Float32BufferAttribute(wheelNorm,3));
const specs=[{g:box(1.72,.46,3.1),p:[0,.06,0],color:true},{g:box(1.18,.40,1.35),p:[0,.43,-.25],c:0x142d42},{g:wheels,p:[0,0,0],c:0x20252e}];
function allocate(n){if(n<=capacity)return;capacity=Math.max(16,2**Math.ceil(Math.log2(n)));for(const p of carParts){scene.remove(p.mesh);p.mesh.dispose();p.mesh.material.dispose()}carParts.length=0;for(const s of specs){const mat=new T.MeshLambertMaterial({color:s.color?0xffffff:s.c});const mesh=new T.InstancedMesh(s.g,mat,capacity);mesh.frustumCulled=false;mesh.count=0;mesh.instanceMatrix.setUsage(T.DynamicDrawUsage);scene.add(mesh);carParts.push({mesh,s})}}
allocate(16);const pos=new T.Vector3(),q=new T.Quaternion(),flip=new T.Quaternion().setFromAxisAngle(new T.Vector3(0,1,0),Math.PI),offset=new T.Vector3(),one=new T.Vector3(1,1,1),matrix=new T.Matrix4(),color=new T.Color();
const rayGeo=new T.BufferGeometry();rayGeo.setAttribute('position',new T.BufferAttribute(new Float32Array(18),3));rayGeo.setAttribute('color',new T.Float32BufferAttribute([1,.22,.18,1,.22,.18,.2,1,.4,.2,1,.4,.2,.55,1,.2,.55,1],3));const rayLines=new T.LineSegments(rayGeo,new T.LineBasicMaterial({vertexColors:true,depthTest:false}));rayLines.frustumCulled=false;rayLines.visible=false;scene.add(rayLines);
function chosen(){if(!state?.cars?.length)return null;return state.cars.find(c=>String(c.id)===$('target').value)||state.cars.find(c=>c.id===state.leader)||state.cars[0]}
function carsDraw(){const cars=state?.cars||[];allocate(cars.length);for(let i=0;i<cars.length;i++){const c=cars[i];q.fromArray(c.q).normalize();if(state.forward<0)q.multiply(flip);pos.fromArray(c.p);color.set(c.finished?0x28d688:c.crashed?0x697782:c.id===state.leader?0xffbb25:0x187bea);for(const {mesh,s} of carParts){offset.fromArray(s.p).applyQuaternion(q).add(pos);matrix.compose(offset,q,one);mesh.setMatrixAt(i,matrix);if(s.color)mesh.setColorAt(i,color)}}for(const {mesh} of carParts){mesh.count=cars.length;mesh.instanceMatrix.needsUpdate=true;if(mesh.instanceColor)mesh.instanceColor.needsUpdate=true}const c=chosen();rayLines.visible=!!(showRays&&c);if(rayLines.visible){q.fromArray(c.q).normalize();if(state.forward<0)q.multiply(flip);const origin=new T.Vector3(0,.25,0).applyQuaternion(q).add(new T.Vector3().fromArray(c.p));const a=rayGeo.attributes.position;for(let i=0;i<3;i++){const theta=(i-1)*Math.PI/4;const d=new T.Vector3(-Math.sin(theta),0,Math.cos(theta)).applyQuaternion(q).multiplyScalar(c.r[i]/state.rayScale);a.setXYZ(i*2,origin.x,origin.y,origin.z);a.setXYZ(i*2+1,origin.x+d.x,origin.y+d.y,origin.z+d.z)}a.needsUpdate=true}}
function updateHUD(){const cars=state.cars||[];$('stats').textContent=`Map ${state.map} · ${cars.filter(c=>!c.crashed).length}/${cars.length} active`;$('caption').textContent=state.caption||'';const sel=$('target'),old=sel.value;const signature=cars.map(c=>c.id+':'+c.name).join('|');if(sel.dataset.signature!==signature){sel.replaceChildren(new Option('Leading car','leader'),...cars.map(c=>new Option(c.name,String(c.id))));sel.value=[...sel.options].some(o=>o.value===old)?old:'leader';sel.dataset.signature=signature}const c=chosen();$('speed').textContent=c?`${Math.round(c.speed)} km/h` : ''}
function showTrack(v, mesh) {
  if(track) scene.remove(track);
  track=mesh;
  scene.add(track);
  const bounds=track.geometry.boundingBox;
  const newCenter=bounds.getCenter(new T.Vector3());
  radius=Math.max(20,bounds.getSize(new T.Vector3()).length()*.65);
  center.copy(newCenter);range=radius*1.5;focus.copy(center);
  if(!ground){
    ground=new T.Mesh(new T.PlaneGeometry(1,1),new T.MeshBasicMaterial({color:0x8cab87}));
    ground.rotation.x=-Math.PI/2;scene.add(ground);
    grid=new T.GridHelper(1,80,0x769a78,0x90ad8a);scene.add(grid);
  }
  ground.scale.set(radius*10,radius*10,1);
  ground.position.set(center.x,bounds.min.y-1.5,center.z);
  grid.scale.setScalar(radius*8);grid.position.copy(ground.position);grid.position.y+=.02;
  version=v;first=true;camera.far=Math.max(10000,radius*15);
  camera.updateProjectionMatrix();carsDraw();
}
const trackMaterial=new T.MeshBasicMaterial({vertexColors:true,side:T.DoubleSide});
const roadColor=new T.Color(0xced6e0),wallColor=new T.Color(0x66809c),underColor=new T.Color(0x8a9bab);
function makeTrack(arr) {
  const g=new T.BufferGeometry();
  g.setAttribute('position',new T.BufferAttribute(arr,3));
  const colors=new Uint8Array(arr.length);
  for(let i=0;i<arr.length;i+=9){
    const ax=arr[i+3]-arr[i],ay=arr[i+4]-arr[i+1],az=arr[i+5]-arr[i+2];
    const bx=arr[i+6]-arr[i],by=arr[i+7]-arr[i+1],bz=arr[i+8]-arr[i+2];
    const nx=ay*bz-az*by,ny=az*bx-ax*bz,nz=ax*by-ay*bx;
    const length=Math.hypot(nx,ny,nz)||1;
    const c=ny/length>.45?roadColor:ny/length<-.45?underColor:wallColor;
    const shade=255*(.72+.28*Math.max(0,(nx*.35+ny*.85+nz*.39)/length));
    for(let j=i;j<i+9;j+=3){
      colors[j]=Math.min(255,Math.round(c.r*shade));
      colors[j+1]=Math.min(255,Math.round(c.g*shade));
      colors[j+2]=Math.min(255,Math.round(c.b*shade));
    }
  }
  g.setAttribute('color',new T.BufferAttribute(colors,3,true));g.computeBoundingBox();
  return new T.Mesh(g,trackMaterial);
}
async function loadTrack(v){
  if(v<=0||v===version)return;
  if(tracks.has(v)){
    const mesh=tracks.get(v);tracks.delete(v);tracks.set(v,mesh);showTrack(v,mesh);return;
  }
  if(loading)return;
  loading=true;
  const ctl=new AbortController(),timer=setTimeout(()=>ctl.abort(),10000);
  try{
    const response=await fetch('./track?version='+v,{signal:ctl.signal});
    if(!response.ok)throw Error('Track changed; retrying');
    const arr=new Float32Array(await response.arrayBuffer());
    if(v!==wanted)return;
    const mesh=makeTrack(arr);tracks.set(v,mesh);
    if(tracks.size>5){
      const oldest=tracks.keys().next().value;
      tracks.get(oldest).geometry.dispose();tracks.delete(oldest);
    }
    showTrack(v,mesh);
  }catch(e){if(v===wanted)console.warn(e)}
  finally{clearTimeout(timer);loading=false;if(wanted>0&&wanted!==v)loadTrack(wanted)}
}
let incoming=null,lastPacket=0,packetInterval=50,packetStart=0,previous=new Map(),packetRate=0,source=null,polling=false,lastHud=0,dirty=true;
function accept(s){const now=performance.now();if(lastPacket){const d=now-lastPacket;if(d>2&&d<5000)packetInterval=.8*packetInterval+.2*d;}lastPacket=now;packetStart=now;const same=state&&state.generation===s.generation&&state.version===s.version;previous=new Map(same?state.cars.map(c=>[c.id,c]):[]);incoming=s;state={...s,cars:s.cars.map(c=>({...c,p:[...c.p],q:[...c.q]}))};wanted=s.version;if(wanted!==version){if(wanted>0)loadTrack(wanted);else if(track){scene.remove(track);track=null;version=0}}dirty=true;$('status').textContent=s.running?(wanted===version?'Live':'Loading 3D track…'):'Waiting for training';}
let lastContact=performance.now();
async function boundedFetch(url){const ctl=new AbortController();const timer=setTimeout(()=>ctl.abort(),3500);try{const res=await fetch(url,{cache:'no-store',signal:ctl.signal});if(!res.ok)throw Error(res.status);return await res.json()}finally{clearTimeout(timer)}}
function connect(){if(source||polling)return;if(!window.EventSource){fallback();return;}source=new EventSource('./stream');source.addEventListener('heartbeat',()=>{lastContact=performance.now()});source.onmessage=e=>{lastContact=performance.now();try{accept(JSON.parse(e.data));}catch(err){console.warn(err)}};source.onerror=()=>{if(performance.now()-lastContact>3500)fallback()};}
async function fallback(){if(polling)return;polling=true;if(source){source.close();source=null}let errors=0;while(polling){try{accept(await boundedFetch('./state'));errors=0}catch(e){errors++;$('status').textContent='Disconnected · retrying automatically';}await new Promise(r=>setTimeout(r,errors?Math.min(2000,250*errors):120))}}
setInterval(()=>{if(!polling&&performance.now()-lastContact>4500)fallback()},5000);
addEventListener('online',()=>{if(!source&&!polling)connect()});
connect();
const qa=new T.Quaternion(),qb=new T.Quaternion();let settling=false;
function interpolate(now){if(!incoming||!state)return false;const t=Math.min(1,(now-packetStart)/Math.max(30,Math.min(500,packetInterval)));if(!dirty&&!settling)return false;for(let i=0;i<incoming.cars.length;i++){const dst=state.cars[i],end=incoming.cars[i],begin=previous.get(end.id);if(!begin)continue;for(let j=0;j<3;j++)dst.p[j]=begin.p[j]+(end.p[j]-begin.p[j])*t;qa.fromArray(begin.q).normalize();qb.fromArray(end.q).normalize();qa.slerp(qb,t).toArray(dst.q)}dirty=false;settling=t<1;return true;}
let highQuality=false;
function resize() {
  const pixelBudget=highQuality?3000000:1050000;
  renderer.setPixelRatio(Math.min(devicePixelRatio, highQuality?1.5:1,
                                 Math.sqrt(pixelBudget/(innerWidth*innerHeight))));
  renderer.setSize(innerWidth,innerHeight);
  camera.aspect=innerWidth/innerHeight;camera.updateProjectionMatrix();
}
resize();
$('quality').onclick=()=>{
  highQuality=!highQuality;resize();$('quality').textContent='Quality: '+(highQuality?'High':'Fast');
};
$('overview').onclick=()=>{mode='overview';range=radius*1.5;focus.copy(center);first=true};$('chase').onclick=()=>{mode='chase';first=true};$('target').onchange=()=>{mode='chase';first=true};$('rays').onclick=()=>{showRays=!showRays;$('rays').textContent='Raycasts: '+(showRays?'on':'off');carsDraw()};
let drag=null;const pointers=new Map();let pinch=null;const cv=renderer.domElement;cv.addEventListener('pointerdown',e=>{cv.setPointerCapture(e.pointerId);pointers.set(e.pointerId,[e.clientX,e.clientY]);drag=[e.clientX,e.clientY];if(pointers.size===2){const [a,b]=[...pointers.values()];pinch=Math.hypot(a[0]-b[0],a[1]-b[1])}});cv.addEventListener('pointermove',e=>{if(!pointers.has(e.pointerId))return;pointers.set(e.pointerId,[e.clientX,e.clientY]);if(pointers.size===2){const [a,b]=[...pointers.values()];const d=Math.hypot(a[0]-b[0],a[1]-b[1]);if(pinch&&d>0)range=T.MathUtils.clamp(range*pinch/d,3,radius*8);pinch=d;mode='overview';return}if(drag){mode='overview';az-=(e.clientX-drag[0])*.008;el=T.MathUtils.clamp(el+(e.clientY-drag[1])*.008,.05,1.52);drag=[e.clientX,e.clientY]}});for(const event of ['pointerup','pointercancel'])cv.addEventListener(event,e=>{pointers.delete(e.pointerId);drag=pointers.size?[...pointers.values()][0]:null;pinch=null});cv.addEventListener('wheel',e=>{e.preventDefault();mode='overview';range=T.MathUtils.clamp(range*Math.exp(e.deltaY*.001),3,radius*8)},{passive:false});
const desired=new T.Vector3(),look=new T.Vector3(),fwd=new T.Vector3(),orbit=new T.Vector3();let frames=0,lastFPS=performance.now(),lastFrame=0;function animate(now=performance.now()){requestAnimationFrame(animate);
const interval=1000/(highQuality?60:30),delta=now-lastFrame;
if(delta<interval-1)return;
lastFrame=now-(Math.max(0,delta-interval)%interval);
if(interpolate(now)&&(wanted===version||wanted===0))carsDraw();if(state&&now-lastHud>250){updateHUD();lastHud=now;}const c=chosen();if(mode==='chase'&&c){q.fromArray(c.q).normalize();fwd.set(0,0,state.forward).applyQuaternion(q);look.fromArray(c.p).addScaledVector(fwd,5);desired.fromArray(c.p).addScaledVector(fwd,-8);desired.y+=4.4;focus.lerp(look,first?1:.15)}else{orbit.set(Math.sin(az)*Math.cos(el),Math.sin(el),Math.cos(az)*Math.cos(el));desired.copy(focus).addScaledVector(orbit,range)}camera.position.lerp(desired,first?1:.18);camera.lookAt(focus);first=false;renderer.render(scene,camera);frames++;if(now-lastFPS>=1000){const fps=Math.round(frames*1000/(now-lastFPS));$('perf').textContent=`${fps} FPS · ${state?.simHz||0}/30 sim Hz · ${lastPacket?Math.round(1000/packetInterval):0} updates/s`;lastFPS=now;frames=0}}animate();addEventListener('resize',resize);
}catch(e){showError('3D viewer could not start: '+e.message+' — make sure WebGL is enabled and Three.js was installed.');console.error(e)}
</script></body></html>
'''


# Real-browser mode uses the 0.6.2 game's own renderer and simulation worker.
# The archived game is served locally and outbound network requests are blocked.
BROWSER_GAME = BUILD / 'polytrack-browser-062'
BROWSER_REPO = 'https://github.com/StaticQuasar931/Polytrack-0.6.2.git'
BROWSER_BRANCH = 'Leaderboard-Testing'
BROWSER_ANCHOR = ',ee=0;d.setAnimationLoop('
BROWSER_WORKER_ANCHOR = 'onmessage=r;let a=performance.now(),o=0;'
BROWSER_WORKER_STEP = r'''onmessage=(event)=>{
    const req=event.data?.polytrackAiStep;
    if(!req){r(event);return;}
    try {
        const samples=[],last=[];
        for(const c of req.cars){
            const car=e.find(v=>v.id===c.native);
            if(!car || !car.hasStarted || !car.isPaused) throw Error('AI car not ready: '+c.native);
            const controls={up:!!c.up,down:!!c.down,left:!!c.left,right:!!c.right,reset:false};
            let final=null,ticks=0,impulse=0,airborne_ticks=0,trailing_air=0;
            for(let j=0;j<req.ticks;j++){
                final=n(car,controls);
                car.frames++;ticks++;
                const view=new DataView(final),flags=view.getUint8(11);
                const countOffset=42+((flags&2)?3:0);
                const count=view.getUint8(countOffset);
                if(count>4)throw Error('Invalid collision count');
                for(let k=0;k<count;k++)impulse=Math.max(impulse,Math.abs(view.getFloat32(countOffset+1+4*k,true)));
                if(flags&0x78)trailing_air=0;
                else {airborne_ticks++;trailing_air++;}
                if(flags&2)break;
            }
            if(final){
                samples.push({buffer:final,ticks,impulse,airborne_ticks,trailing_air});
                if(c.visible)last.push(final.slice(0));
            }
        }
        if(last.length)postMessage({messageType:Ki.UpdateResult,carStateBuffers:last},{transfer:last});
        postMessage({polytrackAiResult:req.id,samples},{transfer:samples.map(s=>s.buffer)});
    } catch(err){postMessage({polytrackAiResult:req.id,error:String(err)});}
};let a=performance.now(),o=0;'''

BROWSER_FIRST_RUN = 'this.isFirstSession()?{type:"tutorial"}:null'
BROWSER_LAUNCH = ',ee=0;window.__aiLoadTrack=(code)=>{const parsed=Ml.A.fromExportString(code);if(!parsed)throw new Error("Invalid track export");t.addCompleteListener(()=>J(parsed.trackMetadata,parsed.trackData,"custom",[],null));return true;};d.setAnimationLoop('

BROWSER_HOOK = r'''
(() => {
  const NativeWorker = window.Worker;
  const send = NativeWorker.prototype.postMessage;
  const H = window.__aiHook = {worker:null, live:null, template:null, started:false, active:false, ids:new Map(), error:null, serial:0, pending:null};
  const finish = (error, samples) => {
    const p=H.pending;
    if(!p)return;
    H.pending=null;clearTimeout(p.timer);
    if(error)p.reject(Error(error));else p.resolve(samples);
  };
  const post = (w, msg) => send.call(w, msg);
  const control = (w,id,c) => post(w,{messageType:6,carId:id,up:!!c.up,right:!!c.right,down:!!c.down,left:!!c.left,reset:false});
  const pause = (w,id,p) => post(w,{messageType:7,carId:id,isPaused:p});
  const decode = b => {
    if (!(b instanceof ArrayBuffer) || b.byteLength !== 227) throw Error('Unexpected 0.6.2 car buffer');
    const d = new DataView(b); let o=4;
    const u24 = () => {const a=d.getUint8(o)|d.getUint8(o+1)<<8|d.getUint8(o+2)<<16;o+=3;return a};
    const f = () => {const n=d.getFloat32(o,true);o+=4;return n};
    const frames=u24(), speed_kmh=f(), flags=d.getUint8(o++), finished=flags&2?u24():null;
    const checkpoint=d.getUint16(o,true);o+=2;
    const position=[f(),f(),f()],quaternion=[f(),f(),f(),f()];
    const count=d.getUint8(o++);if(count>4)throw Error('Invalid collision count');
    let impulse=0;for(let i=0;i<count;i++)impulse=Math.max(impulse,Math.abs(f()));
    if(![speed_kmh,...position,...quaternion,impulse].every(Number.isFinite))throw Error('Non-finite native browser state');
    return {native:d.getInt32(0,true),frames,speed_kmh,finished,checkpoint,position,quaternion,impulse,grounded:!!(flags&0x78)};
  };
  window.Worker = class extends NativeWorker {
    constructor(url,options){
      super(url,options);
      this.addEventListener('error',e=>{
        if(this!==H.worker)return;
        H.error=String(e.message||'Simulation worker error');finish(H.error);
      });
      this.addEventListener('message',e=>{
        if(this!==H.worker || !H.pending || e.data?.polytrackAiResult!==H.pending.id)return;
        finish(e.data.error,e.data.samples);
      });
    }
    postMessage(m,transfer){
      if(m && typeof m==='object'){
        if(m.messageType===3 && m.carRecording==null && typeof m.trackData==='string' && m.mountainVertices!=null){
          // Capture the real game's track and mountain mesh before any transfer.
          finish('The native race changed during an AI step.');
          H.worker=this;H.live=m.carId;H.template=structuredClone(m);H.started=false;H.active=false;H.ids.clear();
        }
        if(this===H.worker && m.carId===H.live){
          if(H.active && m.messageType===5)return;
          if(m.messageType===5){H.started=true;const result=arguments.length>1?send.call(this,m,transfer):send.call(this,m);pause(this,H.live,true);return result;}
          if(H.active && (m.messageType===6||m.messageType===7))return;
          if(H.active && m.messageType===4)H.error='The game discarded the controlled player; restart the run.';
        }
      }
      return arguments.length>1?send.call(this,m,transfer):send.call(this,m);
    }
  };
  H.activate=()=>{
    if(H.error)throw Error(H.error);
    if(!H.worker||!H.template)throw Error('Native race not ready');
    H.active=true;
    if(!H.started)post(H.worker,{messageType:5,carId:H.live,targetSimulationTimeFrames:null});
    H.started=true;
    pause(H.worker,H.live,true);
  };
  H.spawn=(id,visible)=>{
    if(!H.active)throw Error('Native race not active');
    const n=visible?H.live:20000+id;
    if(n>65535||H.ids.has(n))throw Error('Browser car ID collision or car limit');
    H.ids.set(n,id);
    if(!visible){post(H.worker,{...structuredClone(H.template),carId:n,carRecording:null});post(H.worker,{messageType:5,carId:n,targetSimulationTimeFrames:null});pause(H.worker,n,true);}
    else {control(H.worker,n,{});pause(H.worker,n,true);}
    return n;
  };
  H.delete=(ids)=>{for(const [n,id] of [...H.ids]){if(!ids.includes(id))continue;pause(H.worker,n,true);control(H.worker,n,{});if(n!==H.live)post(H.worker,{messageType:4,carId:n});H.ids.delete(n);}};
  H.step=async ({ticks,cars})=>{
    if(H.error)throw Error(H.error);
    if(H.pending)throw Error('Overlapping native steps');
    const byId=new Map([...H.ids].map(([n,id])=>[id,n]));
    const requests=cars.map(c=>{
      const native=byId.get(c.id);
      if(native===undefined)throw Error('Missing native car '+c.id);
      return {...c,native,visible:native===H.live};
    });
    const id=++H.serial;
    const samples=await new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>finish('Timed out waiting for native PolyTrack physics'),10000);
      H.pending={id,resolve,reject,timer};
      post(H.worker,{polytrackAiStep:{id,ticks:Math.max(1,Math.min(1000,Math.trunc(ticks))),cars:requests}});
    });
    const states=new Map();
    for(const {buffer,...stats} of samples){
      const s=decode(buffer);
      states.set(s.native,{...s,...stats});
    }
    return requests.map(c=>({id:c.id,state:states.get(c.native)||null}));
  };
})();
'''


def _browser_main():
    path = BROWSER_GAME / 'main.bundle.js'
    if not path.is_file():
        raise RuntimeError('Run 2D_Driving_Environment.py --setup-browser first.')
    raw = path.read_text(encoding='utf-8')
    if raw.count(BROWSER_ANCHOR) != 1 or raw.count(BROWSER_FIRST_RUN) != 1 or 'Ml.A.fromExportString' not in raw:
        raise RuntimeError('Browser build does not match the supported 0.6.2 launch hook; refusing to run.')
    if not _valid_wasm(BROWSER_GAME / 'polytrack_physics.wasm'):
        raise RuntimeError('Browser physics checksum does not match PolyTrack 0.6.2.')
    return raw.replace(BROWSER_FIRST_RUN, 'null', 1).replace(BROWSER_ANCHOR, BROWSER_LAUNCH, 1).encode('utf-8')


def _browser_worker():
    path = BROWSER_GAME / 'simulation_worker.bundle.js'
    raw = path.read_text(encoding='utf-8')
    if raw.count(BROWSER_WORKER_ANCHOR) != 1 or 'function n(e,r){t.ccall("updateCarModel"' not in raw:
        raise RuntimeError('Browser physics worker does not match the supported PolyTrack 0.6.2 version.')
    return raw.replace(BROWSER_WORKER_ANCHOR, BROWSER_WORKER_STEP, 1).encode('utf-8')


def Setup_Browser():
    BUILD.mkdir(exist_ok=True)
    if not (BROWSER_GAME / 'main.bundle.js').is_file():
        subprocess.run(['git','clone','--depth','1','--single-branch','--branch',BROWSER_BRANCH,BROWSER_REPO,str(BROWSER_GAME)],check=True)
    _browser_main()
    _browser_worker()
    try:
        import playwright.sync_api
    except ImportError as e:
        raise RuntimeError('Install Playwright and Chromium: python3 -m pip install playwright && python3 -m playwright install --with-deps chromium') from e
    # Only the static map geometry and checkpoint table are used in browser mode.
    # Existing simulator binary must be rebuilt to expose the extra static metadata.
    if not BIN.is_file() or not _valid_wasm(WASM) or not (BUILD / 'browser-geometry-v1').is_file():
        Setup()
        (BUILD / 'browser-geometry-v1').write_text('1')
    print('Browser mode installed. Verify it with --browser-smoke-test or open it with --browser-preview.', flush=True)


FRAME_HTML = r'''<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>PolyTrack native browser</title><style>body{margin:0;background:#101827;color:white;font:15px system-ui,sans-serif}header{padding:12px;background:#192534;display:flex;gap:18px;flex-wrap:wrap}img{display:block;width:100%;max-height:calc(100dvh - 75px);object-fit:contain}small{color:#9bd3ff}</style></head><body><header><strong>POLYTRACK / ACTUAL GAME</strong><span id="status">Connecting…</span><small id="info">Waiting for the browser</small></header><img id="screen" alt="Live game stream"><script>
let seq=-1,old=null,errors=0;const status=document.getElementById('status'),info=document.getElementById('info'),img=document.getElementById('screen');
async function get(url){const c=new AbortController(),t=setTimeout(()=>c.abort(),2500);try{const r=await fetch(url,{cache:'no-store',signal:c.signal});if(!r.ok)throw Error(r.status);return r}finally{clearTimeout(t)}}
async function loop(){while(true){try{const s=await (await get('./native-state')).json();info.textContent=s.info||'';status.textContent=s.running?'Live':'Waiting / paused';if(s.seq!==seq&&s.seq>0){const r=await get('./frame.jpg?seq='+s.seq);const url=URL.createObjectURL(await r.blob());img.src=url;if(old)URL.revokeObjectURL(old);old=url;seq=s.seq}errors=0;if(Date.now()/1000-s.time>4&&s.running)status.textContent='Waiting for next game frame…';}catch(e){errors++;status.textContent='Disconnected — reconnecting…';}await new Promise(r=>setTimeout(r,errors?Math.min(2000,150*errors):85));}}loop();
</script></body></html>'''


class NativeFrameViewer:
    def __init__(self, port=VIEWER_PORT):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import urlsplit
        self.lock=threading.Lock();self.frame=b'';self.seq=0;self.timestamp=time.time();self.info='Loading original game';self.running=True
        self.last_viewed = -math.inf
        viewer=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def setup(self):
                super().setup();self.connection.settimeout(5)
            def do_GET(self):
                path=urlsplit(self.path).path
                with viewer.lock:
                    if path=='/': data,kind=FRAME_HTML.encode(),'text/html; charset=utf-8'
                    elif path=='/native-state':
                        viewer.last_viewed = time.monotonic()
                        data,kind=json.dumps(dict(seq=viewer.seq,time=viewer.timestamp,info=viewer.info,running=viewer.running)).encode(),'application/json'
                    elif path=='/frame.jpg' and viewer.frame: data,kind=viewer.frame,'image/jpeg'
                    else: self.send_error(404);return
                try:
                    self.send_response(200);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(data)
                except OSError: pass
        self.server=ThreadingHTTPServer(('0.0.0.0',port),Handler);self.server.daemon_threads=True
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        print('OPEN NATIVE POLYTRACK WINDOW: '+Viewer_URL(self.server.server_port),flush=True)
    def status(self,info,running=True):
        with self.lock:self.info=str(info);self.running=running
    def has_viewer(self):
        with self.lock:return time.monotonic() - self.last_viewed < 4
    def publish(self,frame,info):
        with self.lock:self.frame=frame;self.seq+=1;self.timestamp=time.time();self.info=info;self.running=True
    def close(self):
        self.server.shutdown();self.server.server_close();self.thread.join(timeout=2)


class BrowserSession:
    def __init__(self):
        from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import urlsplit
        from playwright.sync_api import sync_playwright
        patches = {'/main.bundle.js': _browser_main(), '/simulation_worker.bundle.js': _browser_worker()}
        class Assets(SimpleHTTPRequestHandler):
            def __init__(self,*a,**k):super().__init__(*a,directory=str(BROWSER_GAME),**k)
            def log_message(self,*a):pass
            def do_GET(self):
                patched = patches.get(urlsplit(self.path).path)
                if patched is not None:
                    self.send_response(200);self.send_header('Content-Type','application/javascript');self.send_header('Content-Length',str(len(patched)));self.send_header('Cache-Control','no-store');self.end_headers()
                    try:self.wfile.write(patched)
                    except OSError:pass
                else:super().do_GET()
        self.assets=ThreadingHTTPServer(('127.0.0.1',0),Assets);self.assets.daemon_threads=True
        self.asset_thread=threading.Thread(target=self.assets.serve_forever,daemon=True);self.asset_thread.start()
        self.origin=f'http://127.0.0.1:{self.assets.server_port}'
        self.pw=self.browser=self.context=self.page=None
        try:
            self.pw=sync_playwright().start()
            executable = os.environ.get('POLYTRACK_CHROMIUM_EXECUTABLE')
            self.browser=self.pw.chromium.launch(headless=True,executable_path=executable,args=['--use-gl=angle','--use-angle=swiftshader','--enable-unsafe-swiftshader','--disable-background-networking','--disable-background-timer-throttling','--disable-renderer-backgrounding','--disable-backgrounding-occluded-windows'])
            self.context=self.browser.new_context(viewport={'width':960,'height':540},device_scale_factor=1,service_workers='block')
            # Offline/private: no leaderboard submissions or external site connections.
            self.context.route('**/*',lambda route: route.continue_() if route.request.url.startswith(self.origin+'/') else route.abort())
            if hasattr(self.context,'route_web_socket'):
                self.context.route_web_socket('**/*',lambda ws:ws.close())
            self.context.add_init_script(BROWSER_HOOK)
            self.page=self.context.new_page();self.page.set_default_timeout(30000)
        except BaseException:
            self.close();raise
        self.last_capture=0.0
    def load(self,code):
        self.page.goto(self.origin+'/',wait_until='domcontentloaded',timeout=60000)
        self.page.wait_for_function('typeof window.__aiLoadTrack === "function"',timeout=60000)
        self.page.evaluate('(code)=>window.__aiLoadTrack(code)',code)
        self.page.wait_for_function('window.__aiHook?.template || window.__aiHook?.error',timeout=60000)
        self.page.evaluate('()=>window.__aiHook.activate()')
    def call(self,fn,args):
        return self.page.evaluate('(p)=>window.__aiHook[p.fn](...p.args)',dict(fn=fn,args=args))
    def capture(self,viewer,info,force=False):
        now=time.monotonic()
        if not force and (now-self.last_capture<.125 or not viewer.has_viewer()):
            viewer.status(info)
            return
        self.last_capture=now
        frame=self.page.screenshot(type='jpeg',quality=68,timeout=3000)
        viewer.publish(frame,info)
    def close(self):
        for obj in (getattr(self,'context',None),getattr(self,'browser',None)):
            if obj is not None:
                try:obj.close()
                except Exception:pass
        if getattr(self,'pw',None) is not None:
            try:self.pw.stop()
            except Exception:pass
        self.assets.shutdown();self.assets.server_close();self.asset_thread.join(timeout=2)


class BrowserBridge:
    """All movement/physics is from the actual browser worker, not PolySim.
    The Rust utility only decodes static geometry for sensors/checkpoint rewards.
    One visible native player; additional independent cars run in the same worker.
    """
    def __init__(self,map_file,session,meta=None):
        self.session=session;self.states={};self.visible_used=False
        if meta is None:
            result=subprocess.run([str(BIN),str(WASM),str(map_file),'--geometry-only'],capture_output=True,text=True,check=True,timeout=60)
            if result.returncode:
                raise RuntimeError('Cannot decode PolyTrack map: '+(result.stdout or result.stderr).strip())
            self.meta=json.loads(result.stdout.splitlines()[0])['ok']
        else:
            self.meta=meta
        if 'checkpoint_positions' not in self.meta or 'finish_positions' not in self.meta:
            raise RuntimeError('Rebuild the static geometry helper with --setup-browser.')
        self.session.load(map_file.read_text().strip())
    def _next(self,index,pos):
        m=self.meta;cp=m['checkpoint_positions'];fin=m['finish_positions']
        if index!=m['checkpoints']+1 and m['checkpoints']!=0 and index<len(cp) and cp[index] is not None:return cp[index]
        if index==0 and m['checkpoints'] and len(cp)>1 and cp[1] is not None:return cp[1]
        if not fin:raise RuntimeError('Track has no finish position')
        return min(fin,key=lambda p:math.dist(pos,p))
    def call(self,op,**data):
        if op=='spawn':
            i=data['id'];visible=i!=0 and not self.visible_used
            self.session.call('spawn',[i,visible]);self.visible_used|=visible
            p=list(self.meta['start']);q=list(self.meta['quaternion']);state=dict(position=p,quaternion=q,speed_kmh=0.,frames=0,checkpoint=0,next=self._next(0,p),finished=None,impulse=0.,grounded=True,airborne_ticks=0,trailing_air=0,ticks=0)
            self.states[i]=state;return state
        if op=='delete':
            self.session.call('delete',[data['ids']]);
            for i in data['ids']:self.states.pop(i,None)
            return True
        if op=='step':
            rows=self.session.call('step',[data]);out=[]
            for row in rows:
                i=row['id'];s=row['state']
                if s is None:
                    # Paused/finished cars may produce no new sample; never invent movement.
                    s=dict(self.states[i],ticks=0,impulse=0.,airborne_ticks=0,trailing_air=0)
                else:
                    s['next']=self._next(s['checkpoint'],s['position']);self.states[i]=s
                out.append(dict(id=i,state=s))
            if data['cars'] and not any(r['state']['ticks'] for r in out):
                self.empty_steps=getattr(self,'empty_steps',0)+1
                if self.empty_steps>=10:raise RuntimeError('Native browser stopped sending physics frames. Check browser compatibility or restart the race.')
            else:self.empty_steps=0
            return out
        raise ValueError('Unknown browser operation: '+op)
    def close(self):
        if self.states:
            try:self.call('delete',ids=list(self.states))
            except Exception:pass


class DrivingEnvironment:
    def __init__(self):
        self.lock = threading.RLock()
        self.bridge = None
        self.geometry = None
        self._bridge_map_key = None
        self._geometry_cache = OrderedDict()
        self._idle_bridges = OrderedDict()
        self.road_guide = None
        self.pace_assist = os.environ.get('POLYTRACK_PACE_ASSIST') != '0'
        self.progress_landmarks = ()
        self.cars = {}
        self._next_id = 1
        self._native_id = 1
        self.map_number = 1
        self.forward_sign = 1
        self.tick_fraction = 0.0
        self.window = None
        self.viewer = None
        self._closed = False
        self.start_rays = None
        self._warned_maps = set()
        self.generation = 0
        self.sim_hz = 0.0
        self.last_update = 0.0
        self.browser_mode = False
        self.browser_session = None
        self._viewer_error_at = 0.0
        self._last_render_at = 0.0

    def _map_path(self, n):
        p = MAP_DIR / f'map{n}.txt'
        if p.is_file():
            return p
        if n != 1 and (MAP_DIR / 'map1.txt').is_file():
            if n not in self._warned_maps:
                print(f'PolyTrack map{n}.txt not supplied; using map1.txt instead.', file=sys.stderr)
                self._warned_maps.add(n)
            return MAP_DIR / 'map1.txt'
        raise RuntimeError('Missing map1.txt. Run --setup first.')

    def _ensure(self):
        if self.bridge is not None:
            return
        map_file, key = self._map_key(self.map_number)
        cached = self._geometry_cache.get((self.browser_mode, key))
        try:
            original_code = ''.join(map_file.read_text(encoding='utf-8').split())
            code, landmarks = _remove_track_checkpoints(original_code)
        except (ValueError, KeyError, IndexError, struct.error, zlib.error) as exc:
            raise RuntimeError(f'Could not prepare {map_file.name} for a checkpoint-free race: {exc}') from exc
        with tempfile.TemporaryDirectory(prefix='polytrack-race-') as temp:
            race_file = map_file
            if code != original_code:
                race_file = Path(temp) / map_file.name
                race_file.write_text(code, encoding='ascii')
            if self.browser_mode:
                if self.browser_session is None:
                    raise RuntimeError("Call Start_GUI(True) before selecting a map.")
                if self.viewer is not None:self.viewer.status(f"Loading actual PolyTrack map {self.map_number}")
                bridge = BrowserBridge(race_file, self.browser_session, cached[3] if cached else None)
            else:
                bridge = self._idle_bridges.pop(key, None) if cached else None
                if bridge is None:
                    bridge = Bridge(race_file, include_geometry=cached is None)
        try:
            if bridge.meta.get('checkpoints', 0) or any(bridge.meta.get('checkpoint_positions', ())):
                raise RuntimeError('Checkpoint-free track still contains a checkpoint detector')
            if not bridge.meta.get('finish_positions'):
                raise RuntimeError('Track has no finish line, or the bridge needs to be rebuilt with --setup')
            if cached:
                geometry, self.forward_sign, self.start_rays, _ = cached
                self._geometry_cache.move_to_end((self.browser_mode, key))
            else:
                geometry = TrackGeometry(bridge.meta.pop('vertices'))
                self.start_rays = None
                # Determine whether the game's car model uses +Z or -Z as forward.
                first = bridge.call('spawn', id=0)
                for _ in range(8):
                    current = bridge.call('step', ticks=250, cars=[dict(id=0, up=True, down=False, left=False, right=False)])[0]['state']
                    axis = _rotate([0, 0, 1], first['quaternion'])
                    along = sum((a-b)*x for a,b,x in zip(current['position'],first['position'],axis))
                    if abs(along) > 0.25:
                        self.forward_sign = 1 if along > 0 else -1
                        break
                else:
                    raise RuntimeError('Could not calibrate forward direction. Try a track with a clear start.')
                bridge.call('delete', ids=[0])
                self._geometry_cache[(self.browser_mode, key)] = (geometry, self.forward_sign, None, bridge.meta)
                while len(self._geometry_cache) > 5:
                    (browser, stale_key), _ = self._geometry_cache.popitem(last=False)
                    if not browser and stale_key in self._idle_bridges:
                        self._idle_bridges.pop(stale_key).close()
                print("Raycast engine: " + geometry.ray_backend, flush=True)
        except BaseException:
            bridge.close()
            raise
        self.bridge, self.geometry = bridge, geometry
        self.road_guide = RoadGuide.load(map_file)
        self.progress_landmarks = landmarks
        if self.road_guide and self.road_guide.extra_progress:
            after, detour = self.road_guide.extra_progress
            if after <= len(landmarks):
                self.progress_landmarks = landmarks[:after] + detour + landmarks[after:]
        self._bridge_map_key = key
        self.tick_fraction = 0.0

    def _map_key(self, number):
        path = self._map_path(number).resolve()
        stat = path.stat()
        return path, (path, stat.st_mtime_ns, stat.st_size)

    def _yaw(self, q, fallback=0):
        x, _, z = _rotate([0, 0, self.forward_sign], q)
        if math.hypot(x, z) < 1e-6:
            return fallback
        if z < 0 and abs(x) < 1e-6:
            return 0.0
        return math.degrees(math.atan2(x, -z)) % 360

    def set_map(self, number):
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= 5:
            raise ValueError('Map_Number must be an integer from 1 to 5')
        with self.lock:
            _, key = self._map_key(number)
            reuse = self.bridge is not None and not self.browser_mode and key == self._bridge_map_key
            if self.bridge is not None and not self.browser_mode:
                if self.cars:
                    self.bridge.call('delete', ids=[c.native_id for c in self.cars.values()])
                if not reuse:
                    self._idle_bridges[self._bridge_map_key] = self.bridge
                    self.bridge = None
                    if len(self._idle_bridges) > 4:
                        _, oldest = self._idle_bridges.popitem(last=False)
                        oldest.close()
            if not reuse:
                self._stop_bridge()
            self.tick_fraction = 0.0
            self.cars.clear()
            self.generation += 1
            self._next_id = self._native_id = 1
            self.map_number = number
            self._closed = False
            self._ensure()
            self._publish_viewer(force=True)
        return number

    def create_car(self, name=None):
        with self.lock:
            self._ensure()
            if name is None:
                while self._next_id in self.cars:
                    self._next_id += 1
                name = self._next_id
                self._next_id += 1
            if name in self.cars:
                raise ValueError('Duplicate car ID: ' + repr(name))
            native = self._native_id
            self._native_id += 1
            s = self.bridge.call('spawn', id=native)
            c = Car(name, native, s['position'], s['quaternion'])
            c.angle = c.target_angle = self._yaw(c.quaternion)
            c.speed = _clamp(abs(s['speed_kmh']) / MAX_SPEED_KMH, 0, 1)
            self._sample_pace(c)
            self._set_progress_target(c, c.position)
            c.last_frames = s['frames']
            if self.start_rays is None:
                self.start_rays = self.geometry.sensors([c], self.forward_sign)[0]
                key = self.browser_mode, self._bridge_map_key
                geometry, sign, _, meta = self._geometry_cache[key]
                self._geometry_cache[key] = geometry, sign, self.start_rays, meta
            c.rays = list(self.start_rays)
            c.crashed = self._closed
            self.cars[name] = c
            return name

    def get_info(self, name):
        with self.lock:
            c = self.cars[name]
            road = self.road_guide.sample(c.position, c.angle) if self.road_guide else (None, None, 0.0)
            aim, speed_limit = c.pace
            return dict(road_heading_error=road[0], road_offset=road[1], road_guidance=road[2],
                        road_target_angle=aim, road_speed_limit=speed_limit, raycast1=c.rays[0], raycast2=c.rays[1], raycast3=c.rays[2], speed=c.speed,
                        angle=c.angle, crashed=c.crashed, lap=c.laps, elapsed=c.elapsed, progress=c.progress,
                        best_lap_time=c.best_lap_time if c.best_lap_time is not None else 1,
                        finished=c.finished, termination_reason=c.termination_reason or None,
                        position=tuple(c.position), quaternion=tuple(c.quaternion))

    def send_info(self, name, speed, angle):
        speed, angle = float(speed), float(angle)
        if not math.isfinite(speed) or not math.isfinite(angle):
            raise ValueError('Non-finite controls')
        with self.lock:
            c = self.cars[name]
            if not c.crashed:
                c.target_speed = _clamp(speed, 0.0, 1.0)
                c.target_angle = angle % 360

    def _sample_pace(self, c):
        if self.road_guide and self.road_guide.pace:
            c.pace = self.road_guide.pace.sample(c.position, c.speed)

    def _control(self, c):
        target_angle, target_speed = c.target_angle, c.target_speed
        aim, speed_limit = c.pace
        if self.pace_assist and aim is not None:
            # Guided sections provide a steering correction and a speed ceiling.
            # The policy still supplies the requested heading and speed.
            target_angle += PACE_STEERING_BLEND * _angle_difference(aim, target_angle)
            target_speed = min(target_speed, speed_limit)
        error = _angle_difference(target_angle, c.angle)
        direction = 0 if abs(error) < STEERING_DEADBAND else (1 if error > 0 else -1)
        if direction != c.steering_direction or not direction:
            c.steering_balance = 0.0
        c.steering_direction = direction

        # The trainer requests a continuous turn, but PolyTrack takes keys.
        # Carry fractional keypresses over updates so gentle turns stay gentle.
        if direction:
            c.steering_balance += min(1.0, abs(error) / FULL_STEERING_ERROR)
        steer = 0
        if c.steering_balance >= 0.5:
            steer = direction
            c.steering_balance -= 1.0

        speed_error = target_speed - c.speed
        return dict(id=c.native_id, up=speed_error > 0.005,
                    down=speed_error < -0.025 and c.speed > 0.04,
                    left=steer < 0, right=steer > 0)

    def _set_progress_target(self, c, origin):
        if c.landmark_index < len(self.progress_landmarks):
            candidates = (point for point, _ in self.progress_landmarks[c.landmark_index])
        else:
            candidates = self.bridge.meta['finish_positions']
        c.progress_target = min(candidates, key=lambda p: math.dist(origin, p))
        c.segment_initial = math.dist(origin, c.progress_target)

    def _accept(self, c, s, seconds):
        if not all(math.isfinite(x) for x in (*s['position'], *s['quaternion'], s['speed_kmh'])):
            c.crashed, c.termination_reason = True, 'invalid_physics'
            return
        c.elapsed += seconds
        previous_position = c.position
        delta = math.dist(previous_position, s['position'])
        if delta >= 40 or s['frames'] < c.last_frames:
            c.crashed, c.termination_reason = True, 'unexpected_reset'
            return
        c.distance += delta * PIXELS_PER_METRE
        c.last_frames = s['frames']
        c.position = s['position']
        c.quaternion = s['quaternion']
        c.angle = self._yaw(c.quaternion, c.angle)
        c.speed = _clamp(abs(s['speed_kmh']) / MAX_SPEED_KMH, 0, 1)
        if c.landmark_index < len(self.progress_landmarks):
            group = self.progress_landmarks[c.landmark_index]
            motion = tuple(b - a for a, b in zip(previous_position, c.position))
            # Score a landmark crossed between updates. Measure the new segment
            # from the crossing so a fast car keeps the progress in this step.
            for point, radius in group:
                fraction = 0.0
                if delta:
                    projection = sum((p - a) * d for p, a, d in zip(point, previous_position, motion))
                    fraction = _clamp(projection / (delta * delta), 0.0, 1.0)
                nearest = tuple(a + d * fraction for a, d in zip(previous_position, motion))
                distance = math.dist(nearest, point)
                if distance <= radius:
                    c.passed_distance += max(0.0, c.segment_initial - math.dist(nearest, c.progress_target))
                    c.landmark_index += 1
                    self._set_progress_target(c, nearest)
                    break
        remaining = math.dist(c.position, c.progress_target)
        segment = _clamp(c.segment_initial - remaining, -10.0, c.segment_initial)
        c.progress = (c.passed_distance + segment) * PIXELS_PER_METRE
        c.best_progress = max(c.best_progress, c.progress)
        if s['airborne_ticks'] >= round(seconds * 1000):
            c.air += seconds
        else:
            c.air = s['trailing_air'] / 1000
        if s['finished'] is not None:
            c.finished = True
            c.laps = 1
            c.best_lap_time = max(0.001, s['finished'] / 1000.0)
            c.crashed, c.termination_reason = True, 'finished'
            return
        if s['impulse'] > COLLISION_LIMIT:
            c.crashed, c.termination_reason = True, 'collision'
        elif c.position[1] < self.geometry.minimum[1] - 15:
            c.crashed, c.termination_reason = True, 'fell_off'

    def update(self, dt=DT):
        dt = float(dt)
        if not math.isfinite(dt):
            raise ValueError('Non-finite time step')
        dt = _clamp(dt, 0.0, 0.1)
        self._events()
        now = time.perf_counter()
        if self.last_update:
            hz = 1/max(now-self.last_update, .0001)
            self.sim_hz = hz if not self.sim_hz else .12*hz+.88*self.sim_hz
        self.last_update = now
        with self.lock:
            active = [c for c in self.cars.values() if not c.crashed]
            if not active or not dt:
                return
            self.tick_fraction += dt * 1000
            ticks = int(self.tick_fraction + 1e-9)
            self.tick_fraction -= ticks
            if not ticks:
                return
            controls = [self._control(c) for c in active]
            # One request advances all independent cars. No external leaderboard or browser is used.
            rows = self.bridge.call('step', ticks=ticks, cars=controls)
            by_id = {r['id']: r['state'] for r in rows}
            for c in active:
                state=by_id[c.native_id]
                if self.browser_mode:
                    actual_ticks=state.get('ticks',0)
                    if not actual_ticks:continue
                    self._accept(c,state,actual_ticks/1000)
                else:
                    self._accept(c,state,ticks/1000)
            alive = [c for c in active if not c.crashed]
            for c, rays in zip(alive, self.geometry.sensors(alive, self.forward_sign)):
                self._sample_pace(c)
                c.rays = rays

    def get_rewards(self, name):
        with self.lock:
            c = self.cars[name]
            average = c.distance / c.elapsed if c.elapsed else 0.0
            progress_reward = c.best_progress * 3
            useful_speed = c.best_progress / max(c.elapsed, DT)
            ratio = _clamp(useful_speed / (MAX_SPEED_KMH / 3.6 * PIXELS_PER_METRE), 0, 1)
            # Speed breaks close ties in progress. A short, fast crash should
            # lose to a clone that makes it farther around the track.
            speed_bonus = ratio ** 2
            fastest = 30000 / max(1.0, c.best_lap_time) if c.best_lap_time is not None else 0.0
            total = progress_reward + speed_bonus + c.laps * 5000 + fastest * 3
            return dict(distance_reward=round(progress_reward, 2), average_speed=average,
                        speed_bonus=round(speed_bonus, 2), crash_penalty=0.0,
                        timeout_penalty=0.0, lap_bonus=c.laps * 5000.0,
                        fastest_lap_bonus=round(fastest * 3, 2), time_penalty=0.0, total=round(total, 2))

    def check_progress(self, name):
        with self.lock:
            c = self.cars[name]
            r = self.get_rewards(name)
            return dict(crashed=c.crashed, distance=round(c.distance, 2), forward_progress=round(c.best_progress, 2),
                        fastest_lap_time=c.best_lap_time if c.best_lap_time is not None else 1,
                        laps=c.laps, checkpoint=0, average_speed=r['average_speed'], elapsed=round(c.elapsed, 2),
                        reward=r['total'], timed_out=False, finished=c.finished,
                        termination_reason=c.termination_reason or None)

    def get_results(self, name):
        with self.lock:
            c = self.cars[name]
            return dict(car_id=name, crashed=c.crashed, distance_travelled=round(c.distance, 2),
                        forward_progress=round(c.best_progress, 2), lap_count=c.laps, best_lap_time=c.best_lap_time,
                        average_speed=c.distance / c.elapsed if c.elapsed else 0.0, elapsed=round(c.elapsed, 2),
                        reward=self.get_rewards(name), timed_out=False, finished=c.finished,
                        termination_reason=c.termination_reason or None)

    def reset(self):
        with self.lock:
            if self.bridge and self.cars:
                self.bridge.call('delete', ids=[c.native_id for c in self.cars.values()])
            self.cars.clear()
            self.generation += 1
            self._next_id = self._native_id = 1
            self.tick_fraction = 0.0
            if self.browser_mode:
                # Fresh native page/race for the next Spawn_Car, even without Set_Map.
                self._stop_bridge()
            self._publish_viewer(force=True)

    def _stop_bridge(self):
        if self.bridge:
            self.bridge.close()
        self.bridge = self.geometry = self._bridge_map_key = self.road_guide = None
        self.progress_landmarks = ()

    def shutdown(self):
        with self.lock:
            self._stop_bridge()
            for bridge in self._idle_bridges.values():
                bridge.close()
            self._idle_bridges.clear()
            session,self.browser_session=self.browser_session,None
            viewer,self.viewer=self.viewer,None
        if session is not None:session.close()
        if viewer is not None:viewer.close()

    def start_gui(self, UseBrowser=False):
        if not isinstance(UseBrowser,bool):raise TypeError('Start_GUI expects True or False')
        with self.lock:
            if self.window is not None and self.browser_mode==UseBrowser:return True
            if self.cars and self.browser_mode!=UseBrowser:
                raise RuntimeError('Reset cars before switching simulation backend')
            if self.browser_mode!=UseBrowser:
                self.shutdown()
            self.browser_mode=UseBrowser
            if self.viewer is None:
                if UseBrowser:
                    if not (BUILD/'browser-geometry-v1').is_file():
                        raise RuntimeError('Run --setup-browser before using Start_GUI(True).')
                    self.browser_session=BrowserSession()
                    try:self.viewer=NativeFrameViewer()
                    except BaseException:
                        self.browser_session.close();self.browser_session=None;raise
                else:self.viewer=LiveViewer()
            self.window=WindowHandle(self);self._closed=False;self._last_render_at=0.0
            self._publish_viewer(force=True)
        return True

    def _events(self):
        pass

    def _publish_viewer(self, caption='', force=False, running=True):
        if self.viewer is None:return
        try:
            if self.browser_mode:
                count=sum(not c.crashed for c in self.cars.values())
                info=f'Map {self.map_number} · {count}/{len(self.cars)} active · native browser worker · first car visible'
                if caption:info+=' · '+str(caption)
                if not running or self.bridge is None:
                    self.viewer.status(info, running=running)
                else:self.browser_session.capture(self.viewer, info, force=force)
            else:
                if force:self.viewer.last_publish=0.0
                self.viewer.publish(self,caption,running=running)
        except Exception as exc:
            now=time.monotonic()
            if now-self._viewer_error_at>5:
                print('Viewer update failed (training continues): '+str(exc),file=sys.stderr,flush=True)
                self._viewer_error_at=now

    def render(self, caption=''):
        if self.window is None or self.viewer is None:return
        if VIEWER_REALTIME:
            wait = DT - (time.perf_counter() - self._last_render_at)
            if wait > 0:
                time.sleep(wait)
            self._last_render_at = time.perf_counter()
        self._publish_viewer(caption)

    def close_gui(self):
        # Preserve the last frame and the listening port while the Python process lives.
        self._publish_viewer(running=False,force=True)
        self.window=None
        globals()['window']=None


class WindowHandle:
    def __init__(self, env):
        self.env = env
    def mainloop(self):
        while self.env.window is self:
            self.env.render()
    def destroy(self):
        self.env.close_gui()


_env = DrivingEnvironment()
atexit.register(_env.shutdown)
window = None

def Set_Map(Map_Number): return _env.set_map(Map_Number)
def Spawn_Car(Name=None): return _env.create_car(Name)
def Create_Car(Name=None): return _env.create_car(Name)
def Get_Info(CarID): return _env.get_info(CarID)
def Change_Value(CarID, Speed, Angle): return _env.send_info(CarID, Speed, Angle)
def Send_Info(CarID, Speed, Angle): return _env.send_info(CarID, Speed, Angle)
def Update(dt=DT): return _env.update(dt)
def Check_Progress(CarID): return _env.check_progress(CarID)
def Get_Rewards(CarID): return _env.get_rewards(CarID)
def Get_Results(CarID): return _env.get_results(CarID)
def Reset(): return _env.reset()
def Start_GUI(UseBrowser=False):
    global window
    result = _env.start_gui(UseBrowser)
    window = _env.window
    return result

def Render(caption=''): return _env.render(caption)
def Close_GUI(): return _env.close_gui()


def Smoke_Test():
    Set_Map(1)
    a, b = Spawn_Car('Test1'), Spawn_Car('Test2')
    start = Get_Info(a)
    for _ in range(90):
        for name in (a,b):
            info = Get_Info(name)
            Change_Value(name, 0.5, info['angle'] + (15 if name == b else 0))
        Update()
    end = Get_Info(a)
    print('Start:', start)
    print('End:', end)
    print('Progress:', Check_Progress(a))
    assert math.dist(start['position'],end['position']) > 0.1, 'Car did not move'
    assert all(0 <= end[f'raycast{i}'] <= 400 for i in (1,2,3))
    assert Get_Info(a)['position'] != Get_Info(b)['position'], 'Controls did not separate cars'
    assert Check_Progress(a)['checkpoint'] == 0, 'Checkpoint gameplay is still enabled'
    Reset()
    retry = Spawn_Car('FreshStart')
    fresh = Get_Info(retry)
    assert math.dist(start['position'], fresh['position']) < 0.001, 'New attempt did not start at the start line'
    assert not fresh['crashed'] and fresh['elapsed'] == fresh['progress'] == 0
    Reset()
    print(('Browser PolyTrack' if _env.browser_mode else 'PolySim') + ' smoke test passed.')


def Self_Test():
    import numpy as np
    assert _angle_difference(5,355) == 10
    guide = RoadGuide([(10, 0, 0), (-10, 0, 0)])
    assert guide.sample((0, 0, -2), 280) == (-10.0, 2.0, 1.0)
    assert guide.sample((0, 0, 2), 260) == (10.0, -2.0, 1.0)
    assert guide.sample((0, 10, 0), 270) == (None, None, 0.0)
    assert np.allclose(_rotate([0,0,1],[0,0,0,1]),[0,0,1])
    assert np.allclose(_rotate([0,0,1],[0,1,0,0]),[0,0,-1])
    # Test a synthetic 10m wide flat surface using analytic ray intersections.
    class Flat(TrackGeometry):
        def __init__(self):
            self._floor_steps = np.arange(1., MAX_RAY_METRES+.1, 1.5)
            angles = np.deg2rad([-45.,0.,45.])
            self._ray_cos = np.cos(angles)[None,:,None]
            self._ray_sin = np.sin(angles)[None,:,None]
        def distances(self, origins, directions, limit):
            o,d=np.asarray(origins),np.asarray(directions)
            result=np.full(len(o),np.inf)
            mask=d[:,1] < -0.5
            t=-o[mask,1]/d[mask,1]
            hits=o[mask]+d[mask]*t[:,None]
            result[mask]=np.where((abs(hits[:,0])<=5)&(abs(hits[:,2])<=50)&(t>=0),t,np.inf)
            return result
    c=Car('test',1,[0,0.5,0],[0,0,0,1])
    rays=Flat().sensors([c],1)[0]
    assert 18 <= rays[0] <= 24 and 130 <= rays[1] <= 138 and 18 <= rays[2] <= 24, rays
    assert all(0 <= r <= 400 for r in rays)
    class Open(Flat):
        def distances(self, origins, directions, limit):
            d = np.asarray(directions)
            return np.where(d[:,1] < -0.5, 2.25, np.inf)
    assert np.allclose(Open().sensors([c],1)[0], [400,400,400])
    e=DrivingEnvironment(); e.cars['test']=c
    assert e._yaw((0, 1, 0, -1e-8)) == e._yaw((0, 1, 0, 1e-8)) == 0
    assert set(('raycast1','raycast2','raycast3','speed','angle','crashed')).issubset(e.get_info('test'))
    e.send_info('test',2,370)
    assert c.target_speed==1 and c.target_angle==10
    gentle = [e._control(c) for _ in range(9)]
    assert sum(step['right'] for step in gentle) == 4
    assert all(step['up'] and not step['left'] for step in gentle)
    e.send_info('test', 1, 330)
    assert all(e._control(c)['left'] for _ in range(9))
    e.send_info('test', 1, 0)
    straight = e._control(c)
    assert not straight['left'] and not straight['right']
    c.pace, c.speed = (30, 0.3), 0.5
    e.pace_assist = True
    assisted = e._control(c)
    assert assisted['down'] and assisted['right']
    e.pace_assist = False
    unassisted = e._control(c)
    assert unassisted['up'] and not unassisted['right']
    assert c.target_speed == 1 and c.target_angle == 0
    c.elapsed=10; c.distance=100; c.progress=c.best_progress=100
    assert e.check_progress('test')['reward']>0
    from types import SimpleNamespace
    e.geometry = SimpleNamespace(minimum=(0, 0, 0))
    c.progress_target = (0, 0.5, 10)
    c.segment_initial = 10.0
    c.elapsed = 120.0
    state = dict(position=c.position, quaternion=c.quaternion, speed_kmh=0.0, frames=120001,
                 airborne_ticks=0, trailing_air=0, impulse=0.0, finished=None)
    e._accept(c, state, 0.1)
    assert c.elapsed > 120.0 and not c.crashed
    assert not e.check_progress('test')['timed_out'] and e.get_rewards('test')['timeout_penalty']==0
    state['impulse'] = COLLISION_LIMIT + 1.0
    e._accept(c, state, 0.1)
    assert c.crashed and c.termination_reason == 'collision'
    # A car that touches a scoring landmark between updates and then backs
    # away should still be ranked by the furthest part of its run.
    e.bridge = SimpleNamespace(meta={'finish_positions': [(12, 1, 0)]})
    e.progress_landmarks = ((((2, 1, 0), .25),),)
    runner = Car('runner', 2, [0, 1, 0], [0, 0, 0, 1])
    e.cars[runner.car_id] = runner
    e._set_progress_target(runner, runner.position)
    state.update(position=[4, 1, 0], impulse=0)
    e._accept(runner, state, .1)
    assert runner.landmark_index == 1 and runner.progress == 40
    state['position'] = [6, 1, 0]
    e._accept(runner, state, .1)
    best = runner.progress
    state['position'] = [3, 1, 0]
    e._accept(runner, state, .1)
    assert runner.progress < best == e.check_progress('runner')['forward_progress']
    short_fast = Car('short-fast', 3, [0, 1, 0], [0, 0, 0, 1])
    short_fast.best_progress, short_fast.distance, short_fast.elapsed = best - 2, 500, 1
    e.cars[short_fast.car_id] = short_fast
    assert e.get_rewards('runner')['total'] > e.get_rewards('short-fast')['total']
    print('Python geometry, controls, reward and compatibility tests passed (no native engine).')


if __name__ == '__main__':
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--setup',action='store_true')
    parser.add_argument('--wasm')
    parser.add_argument('--setup-viewer',action='store_true')
    parser.add_argument('--preview',action='store_true')
    parser.add_argument('--setup-browser',action='store_true')
    parser.add_argument('--browser-preview',action='store_true')
    parser.add_argument('--browser-smoke-test',action='store_true')
    parser.add_argument('--self-test',action='store_true')
    parser.add_argument('--smoke-test',action='store_true')
    args=parser.parse_args()
    if args.setup: Setup(args.wasm)
    if args.setup_viewer:
        if not BIN.is_file() or not _valid_wasm(WASM) or not (MAP_DIR / 'map1.txt').is_file():
            Setup(args.wasm)
        Setup_Viewer()
        print('Training will open: ' + Viewer_URL(), flush=True)
    if args.setup_browser:Setup_Browser()
    if args.preview or args.browser_preview:
        Start_GUI(args.browser_preview)
        Set_Map(1)
        try:
            while True:
                Reset()
                ids = [Spawn_Car(f'Demo {i+1}') for i in range(5)]
                while True:
                    frame_started = time.perf_counter()
                    for i, name in enumerate(ids):
                        info = Get_Info(name)
                        if not info['crashed']:
                            turn = max(-30, min(30, (info['raycast3']-info['raycast1'])*.12))
                            Change_Value(name, .3+i*.1, info['angle']+turn)
                    Update()
                    Render('Demo controls — Ctrl+C to stop')
                    time.sleep(max(0, DT - (time.perf_counter() - frame_started)))
                    if all(Check_Progress(name)['crashed'] for name in ids):
                        break
                time.sleep(1)
        except KeyboardInterrupt:
            Close_GUI()
    if args.self_test: Self_Test()
    if args.smoke_test: Smoke_Test()
    if args.browser_smoke_test:
        from urllib.request import ProxyHandler, build_opener

        Start_GUI(True)
        try:
            opener = build_opener(ProxyHandler({}))
            url = f'http://127.0.0.1:{_env.viewer.server.server_port}/'
            # Both runs must keep the same viewer available on the same port.
            previous = 0
            for _ in range(2):
                Smoke_Test()
                with opener.open(url + 'native-state', timeout=5) as response:
                    seq = json.load(response)['seq']
                    assert seq > previous, 'Native viewer did not publish a new frame'
                    previous = seq
                with opener.open(url + 'frame.jpg', timeout=5) as response:
                    assert response.read(3) == b'\xff\xd8\xff', 'Native viewer did not stream a JPEG'
            print('Native viewer served frames across two races.')
        finally:
            Close_GUI()
    if not (args.setup or args.self_test or args.smoke_test or args.setup_viewer or args.preview or args.setup_browser or args.browser_preview or args.browser_smoke_test):
        parser.print_help()
