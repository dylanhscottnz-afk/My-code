"""Offline PolyTrack environment compatible with the original driving AI.
Live browser-based 3D viewer with the original PolySim physics.
Run --setup-viewer before training; --setup installs the native bridge if needed.
"""
import atexit
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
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
MAX_RAY_METRES = 40.0
FIRST_LAP_DEADLINE = 30.0
MAX_CAR_TIME = FIRST_LAP_DEADLINE
COLLISION_LIMIT = 300.0
AIR_LIMIT = 2.0
MAX_RUN_TIME = 120.0
WIDTH, HEIGHT = 1040, 760

RUST_GEOMETRY = r'''
// BEGIN PYTHON AI GEOMETRY
impl PreparedTrack {
    pub fn ai_start_quaternion(&self) -> [f32; 4] { self.start.quaternion }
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
    let engine=create_engine();
    let (physics,_)=PolyTrackPhysics::from_file(&engine,args.get(1).ok_or_else(||anyhow!("missing wasm"))?.as_str())?;
    let triangles=prepared.ai_triangles();
    let meta=json!({"start":prepared.start_position(),"quaternion":prepared.ai_start_quaternion(),"checkpoints":prepared.max_checkpoint(),"vertices":triangles});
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
    subprocess.run([cargo, 'build', '--release', '--bin', 'ai_bridge'], cwd=REPO, check=True)
    default = MAP_DIR / 'map1.txt'
    if not default.exists():
        bench = (REPO / 'benches' / 'sim.rs').read_text(encoding='utf-8')
        match = re.search(r'const TRACK\s*:\s*&str\s*=\s*"(PolyTrack[^"]+)"', bench)
        if not match:
            raise RuntimeError('Could not find the upstream benchmark map; export a PolyTrack track into ' + str(default))
        default.write_text(match.group(1) + '\n', encoding='utf-8')
    print('PolySim bridge installed. Maps: ' + str(MAP_DIR))


class Bridge:
    def __init__(self, map_file):
        if not BIN.is_file() or not _valid_wasm(WASM):
            raise RuntimeError('Run 2D_Driving_Environment.py --setup first.')
        self.process = subprocess.Popen([str(BIN), str(WASM), str(map_file)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        try:
            self.meta = self._read()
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
    import numpy as np
    q = np.asarray(q, dtype=float)
    norm = np.linalg.norm(q)
    if norm < 1e-9:
        raise ValueError('Invalid car orientation')
    q = q / norm
    v = np.asarray(v, dtype=float)
    t = 2 * np.cross(q[:3], v)
    return v + q[3] * t + np.cross(q[:3], t)


class TrackGeometry:
    def __init__(self, vertices):
        import numpy as np
        import trimesh
        self.vertices = np.asarray(vertices, dtype=float).reshape(-1, 3)
        if len(self.vertices) < 3 or len(self.vertices) % 3:
            raise ValueError('Missing or invalid collision triangles')
        self.triangles = self.vertices.reshape(-1, 3, 3)
        self.mesh = trimesh.Trimesh(vertices=self.vertices, faces=np.arange(len(self.vertices)).reshape(-1, 3), process=False)
        self.intersector = self.mesh.ray
        try:
            from trimesh.ray.ray_pyembree import RayMeshIntersector
            self.intersector = RayMeshIntersector(self.mesh)
        except ImportError:
            try:
                import rtree
            except ImportError as e:
                raise RuntimeError('Install raycast dependency: python3 -m pip install rtree') from e
        self.minimum = self.vertices.min(axis=0)
        self.maximum = self.vertices.max(axis=0)

    def distances(self, origins, directions):
        import numpy as np
        origins = np.asarray(origins, dtype=float).reshape(-1, 3)
        directions = np.asarray(directions, dtype=float).reshape(-1, 3)
        result = np.full(len(origins), np.inf)
        if not len(origins):
            return result
        points, indexes, _ = self.intersector.intersects_location(origins, directions, multiple_hits=False)
        if len(indexes):
            distances = np.linalg.norm(points - origins[indexes], axis=1)
            np.minimum.at(result, indexes, distances)
        return result

    def sensors(self, cars, forward_sign):
        import numpy as np
        if not cars:
            return []
        origins, directions, ups = [], [], []
        for c in cars:
            pos = np.asarray(c.position, dtype=float)
            up = _rotate([0, 1, 0], c.quaternion)
            forward = _rotate([0, 0, forward_sign], c.quaternion)
            right = np.cross(forward, up)
            for offset in (-45, 0, 45):
                a = math.radians(offset)
                origins.append(pos + up * 0.25)
                directions.append(forward * math.cos(a) + right * math.sin(a))
                ups.append(up)
        origins, directions, ups = map(np.asarray, (origins, directions, ups))
        wall = np.minimum(self.distances(origins, directions), MAX_RAY_METRES)
        # Sample support along each ray to sense unguarded track edges as well as walls.
        # The local up vector allows banked road surfaces; steep changes and jumps remain approximate.
        steps = np.arange(1.0, MAX_RAY_METRES + 0.1, 1.5)
        edge = np.full(len(origins), MAX_RAY_METRES)
        for start in range(0, len(origins), 96):
            stop = min(start + 96, len(origins))
            ray = origins[start:stop, None, :] + directions[start:stop, None, :] * steps[None, :, None]
            lift = ups[start:stop, None, :]
            probes = (ray + lift * 1.5).reshape(-1, 3)
            down = np.broadcast_to(-lift, ray.shape).reshape(-1, 3)
            floor = self.distances(probes, down).reshape(stop - start, -1)
            missing = floor > 4.0
            any_missing = missing.any(axis=1)
            edge[start:stop] = np.where(any_missing, steps[missing.argmax(axis=1)], MAX_RAY_METRES)
        return (np.minimum(wall, edge) * PIXELS_PER_METRE).reshape(-1, 3).tolist()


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
    laps: int = 0
    best_lap_time: object = None
    crashed: bool = False
    timed_out: bool = False
    finished: bool = False
    air: float = 0.0
    checkpoint: int = 0
    next_cp: list = field(default_factory=list)
    segment_initial: float = 0.0
    segment_best: float = 0.0
    passed_distance: float = 0.0
    last_frames: int = 0


VIEWER_PORT = int(os.environ.get('POLYTRACK_PORT', '8080'))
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
        from urllib.parse import urlsplit, parse_qs
        Setup_Viewer()
        self.js = VIEWER_JS.read_bytes()
        self.html = VIEWER_HTML.encode('utf-8')
        self.snapshot = b'{"version":0,"map":1,"running":false,"cars":[],"forward":1,"rayScale":10}'
        self.track = (0, b'')
        self.geometry = None
        self.version = 0
        self.state_lock = threading.Lock()
        viewer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                u = urlsplit(self.path)
                if u.path == '/':
                    payload, kind = viewer.html, 'text/html; charset=utf-8'
                elif u.path == '/three.module.js':
                    payload, kind = viewer.js, 'text/javascript; charset=utf-8'
                elif u.path == '/state':
                    with viewer.state_lock:
                        payload = viewer.snapshot
                    kind = 'application/json'
                elif u.path == '/track':
                    with viewer.state_lock:
                        version, payload = viewer.track
                    if not payload or parse_qs(u.query).get('version') != [str(version)]:
                        self.send_error(404)
                        return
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
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(('0.0.0.0', port), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name='PolyTrack3D')
        self.thread.start()
        print(f'3D viewer listening on http://localhost:{self.port}/', flush=True)
        print('OPEN 3D WINDOW: ' + Viewer_URL(self.port), flush=True)

    def publish(self, env, caption='', running=True):
        with env.lock:
            g = env.geometry
            new_track = None
            if self.geometry is not g:
                self.geometry = g
                self.version += 1
                new_track = (self.version, g.vertices.astype('<f4', copy=False).tobytes()) if g is not None else (0, b'')
            cars = list(env.cars.values())
            active = [c for c in cars if not c.crashed]
            leader = max(active or cars, key=lambda c: c.progress, default=None)
            snapshot = dict(version=self.version if g is not None else 0, map=env.map_number,
                            running=running, caption=str(caption), forward=env.forward_sign,
                            rayScale=PIXELS_PER_METRE, leader=leader.native_id if leader else None,
                            cars=[dict(id=c.native_id, name=str(c.car_id), p=list(c.position), q=list(c.quaternion),
                                       r=list(c.rays), speed=round(c.speed * MAX_SPEED_KMH, 1),
                                       crashed=c.crashed, finished=c.finished) for c in cars])
            payload = json.dumps(snapshot, separators=(',', ':'), allow_nan=False).encode('utf-8')
            with self.state_lock:
                if new_track is not None:
                    self.track = new_track
                self.snapshot = payload

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


VIEWER_HTML = '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><title>PolyTrack AI · 3D live</title>\n<style>\n*{box-sizing:border-box}body{margin:0;background:#101827;color:#eef4ff;font:14px system-ui,sans-serif;overflow:hidden}canvas{display:block;touch-action:none}#panel{position:fixed;top:12px;left:12px;right:12px;display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:13px 15px;border:1px solid #ffffff28;border-radius:14px;background:#0c1726e8;backdrop-filter:blur(10px);z-index:2}strong{font-size:17px;letter-spacing:.04em}#stats{color:#a8c6e4}button,select{font:inherit;padding:8px 10px;color:#f2f7ff;background:#23374d;border:1px solid #637b96;border-radius:7px}button{cursor:pointer}#hint{position:fixed;bottom:12px;left:12px;right:12px;color:#dcecff;background:#0c1726dd;padding:9px 13px;border-radius:9px;pointer-events:none}#status{color:#fbc774}#speed{font-size:16px;font-weight:bold;color:#70ebc2}#caption{max-width:100%;overflow-wrap:anywhere}#error{position:fixed;top:40%;left:10%;right:10%;background:#19283e;padding:22px;border-radius:12px;z-index:3;display:none}\n</style></head><body><div id="panel"><strong>POLYTRACK AI / 3D</strong><span id="stats">Waiting for simulation</span><span id="speed"></span><button id="overview">Overview</button><button id="chase">Chase camera</button><select id="target" aria-label="Choose car"><option value="leader">Leading car</option></select><button id="rays">Raycasts: off</button><span id="status">Connecting…</span><span id="caption"></span></div><div id="hint">Drag to orbit · scroll or pinch to zoom · choose Chase camera to follow a car. Gray cars have stopped; green cars finished.</div><div id="error"></div>\n<script type="module">\nconst $=id=>document.getElementById(id);const showError=e=>{$(\'error\').style.display=\'block\';$(\'error\').textContent=String(e)};\ntry {\nconst T=await import(\'./three.module.js\');\nconst renderer=new T.WebGLRenderer({antialias:true});renderer.setPixelRatio(Math.min(devicePixelRatio,1.8));renderer.setSize(innerWidth,innerHeight);renderer.outputColorSpace=T.SRGBColorSpace;renderer.setClearColor(0x99bddb);document.body.prepend(renderer.domElement);\nconst scene=new T.Scene();scene.background=new T.Color(0x99bddb);const camera=new T.PerspectiveCamera(55,innerWidth/innerHeight,0.1,10000);camera.position.set(45,45,45);const hemi=new T.HemisphereLight(0xffffff,0x465262,2.1);scene.add(hemi);const sun=new T.DirectionalLight(0xfff3da,2.2);sun.position.set(80,130,45);scene.add(sun);\nlet track=null,ground=null,grid=null,version=-1,wanted=-1,loading=false,state=null,mode=\'overview\',showRays=false,range=75,az=0.7,el=0.65,center=new T.Vector3(),focus=new T.Vector3(),radius=70,first=true;\nconst carParts=[];let capacity=0;const box=(w,h,d)=>new T.BoxGeometry(w,h,d);const wheel=new T.CylinderGeometry(.33,.33,.29,12);wheel.rotateZ(Math.PI/2);\nconst specs=[{g:box(1.72,.43,3.1),p:[0,.06,0],color:true},{g:box(1.18,.40,1.35),p:[0,.43,-.25],c:0x142d42},{g:box(.21,.035,2.75),p:[0,.29,.05],c:0xf7f9ff},{g:box(1.55,.12,.28),p:[0,.43,-1.43],c:0x26374b},{g:box(.42,.13,.035),p:[-.53,.09,1.57],c:0xffedba},{g:box(.42,.13,.035),p:[.53,.09,1.57],c:0xffedba},{g:box(1.2,.13,.04),p:[0,.08,-1.57],c:0xef4c45}];for(const x of [-.84,.84])for(const z of [-1.02,1.02])specs.push({g:wheel,p:[x,-.15,z],c:0x20252e});\nfunction allocate(n){if(n<=capacity)return;capacity=Math.max(16,2**Math.ceil(Math.log2(n)));for(const p of carParts){scene.remove(p.mesh);p.mesh.dispose();p.mesh.material.dispose()}carParts.length=0;for(const s of specs){const mat=new T.MeshStandardMaterial({color:s.color?0xffffff:s.c,roughness:.63,metalness:.12});const mesh=new T.InstancedMesh(s.g,mat,capacity);mesh.frustumCulled=false;mesh.count=0;mesh.instanceMatrix.setUsage(T.DynamicDrawUsage);scene.add(mesh);carParts.push({mesh,s})}}\nallocate(16);const pos=new T.Vector3(),q=new T.Quaternion(),flip=new T.Quaternion().setFromAxisAngle(new T.Vector3(0,1,0),Math.PI),offset=new T.Vector3(),one=new T.Vector3(1,1,1),matrix=new T.Matrix4(),color=new T.Color();\nconst rayGeo=new T.BufferGeometry();rayGeo.setAttribute(\'position\',new T.BufferAttribute(new Float32Array(18),3));rayGeo.setAttribute(\'color\',new T.Float32BufferAttribute([1,.22,.18,1,.22,.18,.2,1,.4,.2,1,.4,.2,.55,1,.2,.55,1],3));const rayLines=new T.LineSegments(rayGeo,new T.LineBasicMaterial({vertexColors:true,depthTest:false}));rayLines.frustumCulled=false;rayLines.visible=false;scene.add(rayLines);\nfunction chosen(){if(!state?.cars?.length)return null;return state.cars.find(c=>String(c.id)===$(\'target\').value)||state.cars.find(c=>c.id===state.leader)||state.cars[0]}\nfunction carsDraw(){const cars=state?.cars||[];allocate(cars.length);for(let i=0;i<cars.length;i++){const c=cars[i];q.fromArray(c.q).normalize();if(state.forward<0)q.multiply(flip);pos.fromArray(c.p);color.set(c.finished?0x28d688:c.crashed?0x697782:c.id===state.leader?0xffbb25:0x187bea);for(const {mesh,s} of carParts){offset.fromArray(s.p).applyQuaternion(q).add(pos);matrix.compose(offset,q,one);mesh.setMatrixAt(i,matrix);if(s.color)mesh.setColorAt(i,color)}}for(const {mesh} of carParts){mesh.count=cars.length;mesh.instanceMatrix.needsUpdate=true;if(mesh.instanceColor)mesh.instanceColor.needsUpdate=true}const c=chosen();rayLines.visible=!!(showRays&&c);if(rayLines.visible){q.fromArray(c.q).normalize();if(state.forward<0)q.multiply(flip);const origin=new T.Vector3(0,.25,0).applyQuaternion(q).add(new T.Vector3().fromArray(c.p));const a=rayGeo.attributes.position;for(let i=0;i<3;i++){const theta=(i-1)*Math.PI/4;const d=new T.Vector3(-Math.sin(theta),0,Math.cos(theta)).applyQuaternion(q).multiplyScalar(c.r[i]/state.rayScale);a.setXYZ(i*2,origin.x,origin.y,origin.z);a.setXYZ(i*2+1,origin.x+d.x,origin.y+d.y,origin.z+d.z)}a.needsUpdate=true}}\nfunction updateHUD(){const cars=state.cars||[];$(\'stats\').textContent=`Map ${state.map} · ${cars.filter(c=>!c.crashed).length}/${cars.length} active`;$(\'caption\').textContent=state.caption||\'\';const sel=$(\'target\'),old=sel.value;const signature=cars.map(c=>c.id+\':\'+c.name).join(\'|\');if(sel.dataset.signature!==signature){sel.replaceChildren(new Option(\'Leading car\',\'leader\'),...cars.map(c=>new Option(c.name,String(c.id))));sel.value=[...sel.options].some(o=>o.value===old)?old:\'leader\';sel.dataset.signature=signature}const c=chosen();$(\'speed\').textContent=c?`${Math.round(c.speed)} km/h` : \'\'}\nasync function loadTrack(v){if(loading||v<=0||v===version)return;loading=true;try{const r=await fetch(\'./track?version=\'+v,{cache:\'no-store\'});if(!r.ok)throw Error(\'Track changed; retrying\');const arr=new Float32Array(await r.arrayBuffer());if(v!==wanted)return;const g=new T.BufferGeometry();g.setAttribute(\'position\',new T.BufferAttribute(arr,3));g.computeVertexNormals();g.computeBoundingBox();const cs=new Float32Array(arr.length);const norm=g.attributes.normal.array;const road=new T.Color(0xced6e0),wall=new T.Color(0x66809c),under=new T.Color(0x8a9bab);for(let i=0;i<arr.length;i+=9){const n=norm[i+1];const c=n>.45?road:n<-.45?under:wall;for(let j=i;j<i+9;j+=3){cs[j]=c.r;cs[j+1]=c.g;cs[j+2]=c.b}}g.setAttribute(\'color\',new T.BufferAttribute(cs,3));if(track){scene.remove(track);track.geometry.dispose();track.material.dispose()}track=new T.Mesh(g,new T.MeshStandardMaterial({vertexColors:true,side:T.DoubleSide,roughness:.95}));scene.add(track);const bounds=g.boundingBox;bounds.getCenter(center);radius=Math.max(20,bounds.getSize(new T.Vector3()).length()*.65);range=radius*1.5;focus.copy(center);if(ground){scene.remove(ground);ground.geometry.dispose();ground.material.dispose()}ground=new T.Mesh(new T.PlaneGeometry(radius*10,radius*10),new T.MeshStandardMaterial({color:0x8cab87,roughness:1}));ground.rotation.x=-Math.PI/2;ground.position.set(center.x,bounds.min.y-1.5,center.z);scene.add(ground);if(grid){scene.remove(grid);grid.geometry.dispose();grid.material.dispose()}grid=new T.GridHelper(radius*8,Math.max(10,Math.min(100,Math.ceil(radius))),0x769a78,0x90ad8a);grid.position.copy(ground.position);grid.position.y+=.02;scene.add(grid);version=v;first=true;camera.far=Math.max(10000,radius*15);camera.updateProjectionMatrix();carsDraw()}catch(e){console.warn(e)}finally{loading=false}}\nasync function poll(){try{const r=await fetch(\'./state\',{cache:\'no-store\'});if(!r.ok)throw Error(\'HTTP \'+r.status);const s=await r.json();state=s;wanted=s.version;if(wanted!==version){if(wanted>0)loadTrack(wanted);else if(track){scene.remove(track);track.geometry.dispose();track.material.dispose();track=null;version=0}}if(wanted===version||wanted===0){carsDraw();updateHUD()}$(\'status\').textContent=s.running?(wanted===version?\'Live\':\'Loading 3D track…\'):\'Waiting for training\';}catch(e){$(\'status\').textContent=\'Disconnected · retrying\'}finally{setTimeout(poll,65)}}poll();\n$(\'overview\').onclick=()=>{mode=\'overview\';range=radius*1.5;focus.copy(center);first=true};$(\'chase\').onclick=()=>{mode=\'chase\';first=true};$(\'target\').onchange=()=>{mode=\'chase\';first=true};$(\'rays\').onclick=()=>{showRays=!showRays;$(\'rays\').textContent=\'Raycasts: \'+(showRays?\'on\':\'off\');carsDraw()};\nlet drag=null;const pointers=new Map();let pinch=null;const cv=renderer.domElement;cv.addEventListener(\'pointerdown\',e=>{cv.setPointerCapture(e.pointerId);pointers.set(e.pointerId,[e.clientX,e.clientY]);drag=[e.clientX,e.clientY];if(pointers.size===2){const [a,b]=[...pointers.values()];pinch=Math.hypot(a[0]-b[0],a[1]-b[1])}});cv.addEventListener(\'pointermove\',e=>{if(!pointers.has(e.pointerId))return;pointers.set(e.pointerId,[e.clientX,e.clientY]);if(pointers.size===2){const [a,b]=[...pointers.values()];const d=Math.hypot(a[0]-b[0],a[1]-b[1]);if(pinch&&d>0)range=T.MathUtils.clamp(range*pinch/d,3,radius*8);pinch=d;mode=\'overview\';return}if(drag){mode=\'overview\';az-=(e.clientX-drag[0])*.008;el=T.MathUtils.clamp(el+(e.clientY-drag[1])*.008,.05,1.52);drag=[e.clientX,e.clientY]}});for(const event of [\'pointerup\',\'pointercancel\'])cv.addEventListener(event,e=>{pointers.delete(e.pointerId);drag=pointers.size?[...pointers.values()][0]:null;pinch=null});cv.addEventListener(\'wheel\',e=>{e.preventDefault();mode=\'overview\';range=T.MathUtils.clamp(range*Math.exp(e.deltaY*.001),3,radius*8)},{passive:false});\nconst desired=new T.Vector3(),look=new T.Vector3(),fwd=new T.Vector3();function animate(){requestAnimationFrame(animate);const c=chosen();if(mode===\'chase\'&&c){q.fromArray(c.q).normalize();fwd.set(0,0,state.forward).applyQuaternion(q);look.fromArray(c.p).addScaledVector(fwd,5);desired.fromArray(c.p).addScaledVector(fwd,-8);desired.y+=4.4;focus.lerp(look,first?1:.15)}else{desired.copy(focus).add(new T.Vector3(Math.sin(az)*Math.cos(el),Math.sin(el),Math.cos(az)*Math.cos(el)).multiplyScalar(range))}camera.position.lerp(desired,first?1:.18);camera.lookAt(focus);first=false;renderer.render(scene,camera)}animate();addEventListener(\'resize\',()=>{camera.aspect=innerWidth/innerHeight;camera.updateProjectionMatrix();renderer.setSize(innerWidth,innerHeight)});\n}catch(e){showError(\'3D viewer could not start: \'+e.message+\' — make sure WebGL is enabled and Three.js was installed.\');console.error(e)}\n</script></body></html>\n'


class DrivingEnvironment:
    def __init__(self):
        self.lock = threading.RLock()
        self.bridge = None
        self.geometry = None
        self.cars = {}
        self._next_id = 1
        self._native_id = 1
        self.map_number = 1
        self.forward_sign = 1
        self.max_car_time = MAX_CAR_TIME
        self.tick_fraction = 0.0
        self.window = None
        self.viewer = None
        self._last_frame = 0.0
        self._closed = False
        self.start_rays = None
        self._warned_maps = set()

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
        bridge = Bridge(self._map_path(self.map_number))
        try:
            geometry = TrackGeometry(bridge.meta['vertices'])
            # Determine whether the game's car model uses +Z or -Z as forward.
            first = bridge.call('spawn', id=0)
            current = first
            for _ in range(8):
                current = bridge.call('step', ticks=250, cars=[dict(id=0, up=True, down=False, left=False, right=False)])[0]['state']
                import numpy as np
                delta = np.asarray(current['position']) - np.asarray(first['position'])
                axis = _rotate([0, 0, 1], first['quaternion'])
                along = float(np.dot(delta, axis))
                if abs(along) > 0.25:
                    self.forward_sign = 1 if along > 0 else -1
                    break
            else:
                raise RuntimeError('Could not calibrate forward direction. Try a track with a clear start.')
            bridge.call('delete', ids=[0])
        except BaseException:
            bridge.close()
            raise
        self.bridge, self.geometry = bridge, geometry
        self.start_rays = None
        self.tick_fraction = 0.0

    def _yaw(self, q, fallback=0):
        x, _, z = _rotate([0, 0, self.forward_sign], q)
        if math.hypot(x, z) < 1e-6:
            return fallback
        return math.degrees(math.atan2(x, -z)) % 360

    def set_map(self, number):
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= 5:
            raise ValueError('Map_Number must be an integer from 1 to 5')
        with self.lock:
            self.cars.clear()
            self._next_id = self._native_id = 1
            self._stop_bridge()
            self.map_number = number
            self._closed = False
            self._ensure()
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
            c.checkpoint = s['checkpoint']
            c.next_cp = s['next']
            c.segment_initial = math.dist(c.position, c.next_cp)
            c.last_frames = s['frames']
            if self.start_rays is None:
                self.start_rays = self.geometry.sensors([c], self.forward_sign)[0]
            c.rays = list(self.start_rays)
            c.crashed = self._closed
            self.cars[name] = c
            return name

    def get_info(self, name):
        with self.lock:
            c = self.cars[name]
            return dict(raycast1=c.rays[0], raycast2=c.rays[1], raycast3=c.rays[2], speed=c.speed,
                        angle=c.angle, crashed=c.crashed, lap=c.laps, elapsed=c.elapsed, progress=c.progress,
                        best_lap_time=c.best_lap_time if c.best_lap_time is not None else 1,
                        finished=c.finished, position=tuple(c.position), quaternion=tuple(c.quaternion))

    def send_info(self, name, speed, angle):
        speed, angle = float(speed), float(angle)
        if not math.isfinite(speed) or not math.isfinite(angle):
            raise ValueError('Non-finite controls')
        with self.lock:
            c = self.cars[name]
            if not c.crashed:
                c.target_speed = _clamp(speed, 0.0, 1.0)
                c.target_angle = angle % 360

    def _control(self, c):
        error = _angle_difference(c.target_angle, c.angle)
        speed_error = c.target_speed - c.speed
        return dict(id=c.native_id, up=speed_error > 0.005,
                    down=speed_error < -0.025 and c.speed > 0.04,
                    left=error < -2.0, right=error > 2.0)

    def _accept(self, c, s, seconds):
        if not all(math.isfinite(x) for x in s['position'] + s['quaternion'] + [s['speed_kmh']]):
            c.crashed = True
            return
        c.elapsed += seconds
        delta = math.dist(c.position, s['position'])
        if delta < 40:
            c.distance += delta * PIXELS_PER_METRE
        else:
            c.crashed = True
        c.position = s['position']
        c.quaternion = s['quaternion']
        c.angle = self._yaw(c.quaternion, c.angle)
        c.speed = _clamp(abs(s['speed_kmh']) / MAX_SPEED_KMH, 0, 1)
        if s['checkpoint'] > c.checkpoint:
            c.passed_distance += max(0, c.segment_initial)
            c.segment_initial = math.dist(c.position, s['next'])
            c.segment_best = 0.0
            c.checkpoint = s['checkpoint']
            c.next_cp = s['next']
        remaining = math.dist(c.position, c.next_cp)
        segment = _clamp(c.segment_initial - remaining, -10.0, c.segment_initial)
        c.progress = (c.passed_distance + segment) * PIXELS_PER_METRE
        c.segment_best = max(c.segment_best, segment)
        if s['airborne_ticks'] >= round(seconds * 1000):
            c.air += seconds
        else:
            c.air = s['trailing_air'] / 1000
        if s['finished'] is not None:
            c.finished = True
            c.laps = 1
            c.best_lap_time = max(0.001, s['finished'] / 1000.0)
            c.crashed = True
            return
        if s['impulse'] > COLLISION_LIMIT or c.air >= AIR_LIMIT or c.position[1] < self.geometry.minimum[1] - 15:
            c.crashed = True
        elif (self.max_car_time is not None and c.elapsed >= self.max_car_time) or c.elapsed >= MAX_RUN_TIME:
            c.timed_out = True
            c.crashed = True

    def update(self, dt=DT):
        dt = _clamp(float(dt), 0.0, 0.1)
        self._events()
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
                self._accept(c, by_id[c.native_id], ticks / 1000)
            alive = [c for c in active if not c.crashed]
            for c, rays in zip(alive, self.geometry.sensors(alive, self.forward_sign)):
                c.rays = rays

    def get_rewards(self, name):
        with self.lock:
            c = self.cars[name]
            average = c.distance / c.elapsed if c.elapsed else 0.0
            progress_reward = max(-100.0, c.progress)
            factor = min(1.0, max(0.0, c.progress) / 1500.0)
            ratio = _clamp(average / (MAX_SPEED_KMH / 3.6 * PIXELS_PER_METRE), 0, 1)
            speed_bonus = 5000 * ratio ** 2 * factor
            fastest = 30000 / max(1.0, c.best_lap_time) if c.best_lap_time is not None else 0.0
            penalty = 10000.0 if c.timed_out else 0.0
            total = progress_reward * 3 + speed_bonus * 3 + c.laps * 5000 + fastest * 3 - penalty
            return dict(distance_reward=round(progress_reward, 2), average_speed=average, speed_bonus=round(speed_bonus, 2),
                        crash_penalty=0.0, timeout_penalty=penalty, lap_bonus=c.laps * 1000.0,
                        fastest_lap_bonus=round(fastest, 2), time_penalty=0.0, total=round(total, 2))

    def check_progress(self, name):
        with self.lock:
            c = self.cars[name]
            r = self.get_rewards(name)
            return dict(crashed=c.crashed, distance=round(c.distance, 2), forward_progress=round(c.progress, 2),
                        fastest_lap_time=c.best_lap_time if c.best_lap_time is not None else 1,
                        laps=c.laps, average_speed=r['average_speed'], elapsed=round(c.elapsed, 2),
                        reward=r['total'], timed_out=c.timed_out, finished=c.finished)

    def get_results(self, name):
        with self.lock:
            c = self.cars[name]
            return dict(car_id=name, crashed=c.crashed, distance_travelled=round(c.distance, 2),
                        forward_progress=round(c.progress, 2), lap_count=c.laps, best_lap_time=c.best_lap_time,
                        average_speed=c.distance / c.elapsed if c.elapsed else 0.0, elapsed=round(c.elapsed, 2),
                        reward=self.get_rewards(name), timed_out=c.timed_out, finished=c.finished)

    def reset(self):
        with self.lock:
            if self.bridge and self.cars:
                self.bridge.call('delete', ids=[c.native_id for c in self.cars.values()])
            self.cars.clear()
            self._next_id = self._native_id = 1
            self.tick_fraction = 0.0

    def _stop_bridge(self):
        if self.bridge:
            self.bridge.close()
        self.bridge = self.geometry = None

    def shutdown(self):
        with self.lock:
            self._stop_bridge()
            viewer, self.viewer = self.viewer, None
        if viewer is not None:
            viewer.close()

    def start_gui(self):
        if self.window is not None:
            return True
        if self.viewer is None:
            self.viewer = LiveViewer()
        self.window = WindowHandle(self)
        self._closed = False
        self._last_frame = 0.0
        self.viewer.publish(self)
        return True

    def _events(self):
        pass

    def render(self, caption=''):
        if self.window is None or self.viewer is None:
            return
        wait = DT - (time.perf_counter() - self._last_frame)
        if wait > 0:
            time.sleep(wait)
        self._last_frame = time.perf_counter()
        self.viewer.publish(self, caption)

    def close_gui(self):
        if self.viewer is not None:
            self.viewer.publish(self, running=False)
        self.window = None
        globals()['window'] = None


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
def Start_GUI():
    global window
    result = _env.start_gui()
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
    Reset()
    print('PolySim smoke test passed.')


def Self_Test():
    import numpy as np
    assert _angle_difference(5,355) == 10
    assert np.allclose(_rotate([0,0,1],[0,0,0,1]),[0,0,1])
    assert np.allclose(_rotate([0,0,1],[0,1,0,0]),[0,0,-1])
    # Test a synthetic 10m wide flat surface using analytic ray intersections.
    class Flat(TrackGeometry):
        def __init__(self): pass
        def distances(self, origins, directions):
            o,d=np.asarray(origins),np.asarray(directions)
            result=np.full(len(o),np.inf)
            mask=d[:,1] < -0.5
            t=-o[mask,1]/d[mask,1]
            hits=o[mask]+d[mask]*t[:,None]
            result[mask]=np.where((abs(hits[:,0])<=5)&(abs(hits[:,2])<=50)&(t>=0),t,np.inf)
            return result
    c=Car('test',1,[0,0.5,0],[0,0,0,1])
    rays=Flat().sensors([c],1)[0]
    assert 65 <= rays[0] <= 85 and rays[1] == 400 and 65 <= rays[2] <= 85, rays
    e=DrivingEnvironment(); e.cars['test']=c
    assert set(('raycast1','raycast2','raycast3','speed','angle','crashed')).issubset(e.get_info('test'))
    e.send_info('test',2,370)
    assert c.target_speed==1 and c.target_angle==10
    assert e._control(c)['up'] and e._control(c)['right']
    c.elapsed=10; c.distance=100; c.progress=100
    assert e.check_progress('test')['reward']>0
    c.timed_out=True
    assert e.get_rewards('test')['timeout_penalty']==10000
    print('Python geometry, controls, reward and compatibility tests passed (no native engine).')


if __name__ == '__main__':
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--setup',action='store_true')
    parser.add_argument('--wasm')
    parser.add_argument('--setup-viewer',action='store_true')
    parser.add_argument('--preview',action='store_true')
    parser.add_argument('--self-test',action='store_true')
    parser.add_argument('--smoke-test',action='store_true')
    args=parser.parse_args()
    if args.setup: Setup(args.wasm)
    if args.setup_viewer:
        if not BIN.is_file() or not _valid_wasm(WASM) or not (MAP_DIR / 'map1.txt').is_file():
            Setup(args.wasm)
        Setup_Viewer()
        print('Training will open: ' + Viewer_URL(), flush=True)
    if args.preview:
        Set_Map(1)
        Start_GUI()
        try:
            while True:
                Reset()
                ids = [Spawn_Car(f'Demo {i+1}') for i in range(5)]
                for _ in range(900):
                    for i, name in enumerate(ids):
                        info = Get_Info(name)
                        if not info['crashed']:
                            turn = max(-30, min(30, (info['raycast3']-info['raycast1'])*.12))
                            Change_Value(name, .3+i*.1, info['angle']+turn)
                    Update()
                    Render('Demo controls — Ctrl+C to stop')
                    if all(Check_Progress(name)['crashed'] for name in ids):
                        break
                time.sleep(1)
        except KeyboardInterrupt:
            Close_GUI()
    if args.self_test: Self_Test()
    if args.smoke_test: Smoke_Test()
    if not (args.setup or args.self_test or args.smoke_test or args.setup_viewer or args.preview):
        parser.print_help()