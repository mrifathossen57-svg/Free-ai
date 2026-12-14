from flask import Flask, render_template_string, request, redirect, url_for, jsonify, session, flash, send_file
import os
import zipfile
import shutil
import threading
import subprocess
import psutil
import json
from datetime import datetime, timedelta
import time
import uuid
import signal
import sys
import socket
import hashlib
import secrets
import re
import shlex
from functools import wraps
import base64
from io import BytesIO
from PIL import Image, ImageDraw, ImageFont

# Railway: set a Volume (e.g. mounted at /data) and the variable DATA_DIR=/data
# -> servers, logs, users and all uploads are kept there and survive redeploys.
_DATA_DIR = os.environ.get('DATA_DIR')
if _DATA_DIR:
    os.makedirs(_DATA_DIR, exist_ok=True)
    os.chdir(_DATA_DIR)

app = Flask(__name__)

def _load_secret_key():
    if os.environ.get('SECRET_KEY'):
        return os.environ['SECRET_KEY']
    try:
        with open('secret.key') as f:
            key = f.read().strip()
            if key:
                return key
    except FileNotFoundError:
        pass
    key = secrets.token_hex(32)
    with open('secret.key', 'w') as f:
        f.write(key)
    return key

app.secret_key = _load_secret_key()

def ensure_node():
    '''Make node/npm/npx available even when the host image has no Node.js.'''
    if shutil.which('node') and shutil.which('npm'):
        return True
    try:
        try:
            import nodejs_wheel
        except ImportError:
            subprocess.run([sys.executable, '-m', 'pip', 'install', 'nodejs-wheel-binaries'], timeout=600)
            import importlib
            importlib.invalidate_caches()
            import nodejs_wheel
        root = os.path.dirname(os.path.abspath(nodejs_wheel.__file__))
        node = os.path.join(root, 'bin', 'node')
        shims = os.path.abspath('.shims')
        os.makedirs(shims, exist_ok=True)
        targets = {'node': [node]}
        for tool in ('npm', 'npx'):
            targets[tool] = [node, os.path.join(root, 'lib', 'node_modules', 'npm', 'bin', tool + '-cli.js')]
        for name, parts in targets.items():
            path = os.path.join(shims, name)
            with open(path, 'w') as f:
                f.write('#!/bin/sh\nexec ' + ' '.join(shlex.quote(x) for x in parts) + ' "$@"\n')
            os.chmod(path, 0o755)
        os.chmod(node, 0o755)
        os.environ['PATH'] = os.pathsep.join([shims, os.path.join(root, 'bin'), os.environ.get('PATH', '')])
        return True
    except Exception as e:
        print(f'Node.js setup failed: {e}')
        return False

ENV_KEY_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')

def server_env(srv):
    env = os.environ.copy()
    env.pop('SECRET_KEY', None)
    env.pop('ADMIN_PASSWORD', None)
    env.update(srv.get('env') or {})
    env.update({'PORT': str(srv['port']), 'SERVER_PORT': str(srv['port'])})
    env.setdefault('HOST', '0.0.0.0')
    env['PYTHONUNBUFFERED'] = '1'
    return env

class DomainManager:
    '''Public HTTPS address for a running website (Cloudflare quick tunnel).'''
    tunnels = {}
    lock = threading.Lock()
    binary = os.path.abspath('cloudflared')

    @classmethod
    def ensure_binary(cls):
        found = shutil.which('cloudflared')
        if found:
            return found
        if os.path.isfile(cls.binary):
            return cls.binary
        import platform
        import urllib.request
        machine = platform.machine().lower()
        arch = {'x86_64': 'amd64', 'amd64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64',
                'armv7l': 'arm', 'i686': '386', 'i386': '386'}.get(machine)
        if not sys.platform.startswith('linux') or not arch:
            raise RuntimeError('Unsupported system: ' + machine)
        url = 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-' + arch
        tmp = cls.binary + '.tmp'
        with urllib.request.urlopen(url, timeout=120) as r, open(tmp, 'wb') as f:
            shutil.copyfileobj(r, f)
        os.chmod(tmp, 0o755)
        os.replace(tmp, cls.binary)
        return cls.binary

    @staticmethod
    def web_port(server_id):
        '''Port the running script is really listening on, or None.'''
        info = server_processes.get(server_id)
        srv = server_manager.servers.get(server_id)
        if not info or not srv or info['process'].poll() is not None:
            return None
        ports = []
        try:
            parent = psutil.Process(info['process'].pid)
            for proc in [parent] + parent.children(recursive=True):
                try:
                    getter = getattr(proc, 'net_connections', None) or proc.connections
                    ports += [c.laddr.port for c in getter(kind='inet') if c.status == psutil.CONN_LISTEN]
                except psutil.Error:
                    pass
        except psutil.Error:
            pass
        if srv['port'] in ports:
            return srv['port']
        if ports:
            return sorted(ports)[0]
        try:
            with socket.create_connection(('127.0.0.1', srv['port']), timeout=1):
                return srv['port']
        except OSError:
            return None

    @classmethod
    def url(cls, server_id):
        t = cls.tunnels.get(server_id)
        if t and t['process'].poll() is None:
            return t['url']
        return None

    @classmethod
    def start(cls, server_id):
        with cls.lock:
            port = cls.web_port(server_id)
            if not port:
                return False, 'No website found. Start the server first; a website must listen on the PORT variable. Bots have no domain.'
            t = cls.tunnels.get(server_id)
            if cls.url(server_id) and t['port'] == port:
                return True, t['url']
            cls.stop(server_id)
            try:
                binary = cls.ensure_binary()
                log_path = os.path.join(server_manager.servers[server_id]['log_path'], 'domain.log')
                with open(log_path, 'w') as log:
                    proc = subprocess.Popen(
                        [binary, 'tunnel', '--no-autoupdate', '--protocol', 'http2',
                         '--url', f'http://127.0.0.1:{port}'],
                        stdout=log, stderr=subprocess.STDOUT)
                for _ in range(80):
                    time.sleep(0.5)
                    with open(log_path, errors='ignore') as f:
                        m = re.search(r'https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com', f.read())
                    if m:
                        cls.tunnels[server_id] = {'process': proc, 'url': m.group(0), 'port': port}
                        return True, m.group(0)
                    if proc.poll() is not None:
                        break
                proc.kill()
                return False, 'Could not create a domain. See domain.log in the server logs folder.'
            except Exception as e:
                return False, f'Could not create a domain: {e}'

    @classmethod
    def stop(cls, server_id):
        t = cls.tunnels.pop(server_id, None)
        if t and t['process'].poll() is None:
            t['process'].terminate()

# Configuration
UPLOAD_FOLDER = 'uploads'
SERVERS_FOLDER = 'servers'
LOGS_FOLDER = 'logs'
USERS_FILE = 'users.json'
VIP_PLANS_FILE = 'vip_plans.json'
PROFILE_PICS_FOLDER = 'profile_pics'

# Ensure directories exist
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(SERVERS_FOLDER, exist_ok=True)
os.makedirs(LOGS_FOLDER, exist_ok=True)
os.makedirs(PROFILE_PICS_FOLDER, exist_ok=True)

# Global dictionary to track server processes
server_processes = {}

def get_available_port(start_port=5000, max_attempts=100):
    """Find an available port starting from start_port"""
    port = start_port
    attempts = 0
    
    while attempts < max_attempts:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(('0.0.0.0', port))
                return port
        except OSError:
            port += 1
            attempts += 1
    
    return start_port

def generate_default_avatar(username, size=100):
    """Generate a default avatar with user's initials"""
    img = Image.new('RGB', (size, size), color=get_random_color())
    draw = ImageDraw.Draw(img)
    
    try:
        font = ImageFont.truetype("arial.ttf", size//2)
    except:
        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", size//2)
        except:
            font = ImageFont.load_default()
    
    initials = ''.join([name[0].upper() for name in username.split()[:2]]) or username[0].upper()
    
    bbox = draw.textbbox((0, 0), initials, font=font)
    text_width = bbox[2] - bbox[0]
    text_height = bbox[3] - bbox[1]
    x = (size - text_width) // 2
    y = (size - text_height) // 2
    
    draw.text((x, y), initials, fill=(255, 255, 255), font=font)
    
    buffer = BytesIO()
    img.save(buffer, format='PNG')
    return buffer.getvalue()

def get_random_color():
    """Generate a random color for avatar background"""
    colors = [
        (41, 128, 185), (39, 174, 96), (142, 68, 173), (230, 126, 34),
        (231, 76, 60), (52, 152, 219), (155, 89, 182), (26, 188, 156),
    ]
    return secrets.choice(colors)

class AutoInstaller:
    """Automatic dependency installer for Python projects"""
    
    @staticmethod
    def install_dependencies(server_path, log_file_path=None):
        """
        Automatically install dependencies from requirements.txt
        Returns: (success, message, log_content)
        """
        requirements_file = os.path.join(server_path, 'requirements.txt')
        
        if not os.path.exists(requirements_file):
            return True, "No requirements.txt found. Skipping dependency installation.", ""
        
        try:
            log_content = []
            log_content.append(f"📦 Installing dependencies from requirements.txt")
            log_content.append(f"📄 Requirements file: {requirements_file}")
            
            with open(requirements_file, 'r') as f:
                requirements = f.read().strip()
            
            if not requirements:
                log_content.append("ℹ️ requirements.txt is empty. Skipping.")
                return True, "No dependencies to install.", "\n".join(log_content)
            
            log_content.append(f"📋 Dependencies to install:\n{requirements}")
            
            # Get Python command
            python_cmd = 'python3' if sys.platform != 'win32' else 'python'
            
            # Install using pip
            install_cmd = f"{python_cmd} -m pip install -r requirements.txt"
            
            log_content.append(f"🚀 Running: {install_cmd}")
            
            process = subprocess.Popen(
                install_cmd,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=server_path,
                text=True
            )
            
            stdout, stderr = process.communicate(timeout=300)
            
            log_content.append("=" * 50)
            log_content.append("STDOUT:")
            log_content.append(stdout)
            log_content.append("=" * 50)
            log_content.append("STDERR:")
            log_content.append(stderr)
            log_content.append("=" * 50)
            
            if process.returncode == 0:
                log_content.append("✅ Dependencies installed successfully!")
                success = True
                message = "Dependencies installed successfully."
            else:
                log_content.append(f"❌ Failed to install dependencies. Return code: {process.returncode}")
                success = False
                message = f"Failed to install dependencies. Error: {stderr[:200]}"
            
            if log_file_path:
                with open(log_file_path, 'w', encoding='utf-8') as f:
                    f.write("\n".join(log_content))
            
            return success, message, "\n".join(log_content)
            
        except subprocess.TimeoutExpired:
            error_msg = "❌ Dependency installation timed out after 5 minutes."
            if log_file_path:
                with open(log_file_path, 'w', encoding='utf-8') as f:
                    f.write(error_msg)
            return False, "Installation timed out.", error_msg
            
        except Exception as e:
            error_msg = f"❌ Error installing dependencies: {str(e)}"
            if log_file_path:
                with open(log_file_path, 'w', encoding='utf-8') as f:
                    f.write(error_msg)
            return False, f"Error: {str(e)}", error_msg
    
    @staticmethod
    def check_and_install_packages(server_path, packages, log_file_path=None):
        """Install specific packages"""
        if not packages:
            return True, "No packages specified.", ""
        
        try:
            log_content = []
            log_content.append(f"📦 Installing specific packages: {', '.join(packages)}")
            
            python_cmd = 'python3' if sys.platform != 'win32' else 'python'
            
            for package in packages:
                log_content.append(f"\n📥 Installing: {package}")
                
                install_cmd = f"{python_cmd} -m pip install {package}"
                log_content.append(f"🚀 Running: {install_cmd}")
                
                process = subprocess.Popen(
                    install_cmd,
                    shell=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=server_path,
                    text=True
                )
                
                stdout, stderr = process.communicate(timeout=120)
                
                if process.returncode == 0:
                    log_content.append(f"✅ Successfully installed {package}")
                else:
                    log_content.append(f"❌ Failed to install {package}")
                    log_content.append(f"Error: {stderr[:200]}")
            
            if log_file_path:
                with open(log_file_path, 'a', encoding='utf-8') as f:
                    f.write("\n".join(log_content))
            
            return True, "Package installation completed.", "\n".join(log_content)
            
        except Exception as e:
            error_msg = f"❌ Error: {str(e)}"
            if log_file_path:
                with open(log_file_path, 'a', encoding='utf-8') as f:
                    f.write(error_msg)
            return False, f"Error: {str(e)}", error_msg

class VIPManager:
    def __init__(self):
        self.vip_plans_file = VIP_PLANS_FILE
        self.load_vip_plans()
    
    def load_vip_plans(self):
        default_plans = {
            'free': {
                'name': 'Free',
                'max_servers': 1,
                'price': 0,
                'features': ['1 Server', 'Basic Support', '30 Days Expiry', 'File Editor', 'Terminal Access']
            },
            'basic': {
                'name': 'Basic VIP',
                'max_servers': 10,
                'price': 5.99,
                'duration_days': 30,
                'features': ['10 Servers', 'Priority Support', '30 Days VIP', 'Auto Install System', 'Faster Support']
            },
            'pro': {
                'name': 'Pro VIP',
                'max_servers': 25,
                'price': 12.99,
                'duration_days': 30,
                'features': ['25 Servers', '24/7 Support', 'Auto Install System', '30 Days VIP', 'Priority Processing']
            },
            'enterprise': {
                'name': 'Enterprise VIP',
                'max_servers': 100,
                'price': 29.99,
                'duration_days': 30,
                'features': ['100 Servers', '24/7 Priority Support', 'Auto Install System', 'Backup System', '30 Days VIP']
            }
        }
        
        if os.path.exists(self.vip_plans_file):
            with open(self.vip_plans_file, 'r') as f:
                self.plans = json.load(f)
        else:
            self.plans = default_plans
            self.save_vip_plans()
    
    def save_vip_plans(self):
        with open(self.vip_plans_file, 'w') as f:
            json.dump(self.plans, f, indent=4)
    
    def get_plan(self, plan_id):
        return self.plans.get(plan_id)
    
    def get_all_plans(self):
        return self.plans
    
    def update_plan(self, plan_id, plan_data):
        if plan_id in self.plans:
            self.plans[plan_id].update(plan_data)
            self.save_vip_plans()
            return True
        return False
    
    def activate_vip(self, user, plan_id):
        plan = self.get_plan(plan_id)
        if not plan:
            return False, "Invalid VIP plan"
        
        user['is_vip'] = True
        user['vip_plan'] = plan_id
        user['max_servers'] = plan['max_servers']
        user.pop('custom_max_servers', None)
        
        if plan_id != 'free':
            user['vip_expiry'] = (datetime.now() + timedelta(days=plan['duration_days'])).isoformat()
        else:
            user['vip_expiry'] = (datetime.now() + timedelta(days=30)).isoformat()
        
        return True, f"VIP {plan['name']} activated successfully"

class UserManager:
    def __init__(self):
        self.users_file = USERS_FILE
        self.vip_manager = VIPManager()
        self.load_users()
    
    def load_users(self):
        if os.path.exists(self.users_file):
            with open(self.users_file, 'r') as f:
                self.users = json.load(f)
        else:
            self.users = {}
    
    def save_users(self):
        with open(self.users_file, 'w') as f:
            json.dump(self.users, f, indent=4)
    
    def hash_password(self, password):
        return hashlib.sha256(password.encode()).hexdigest()
    
    def create_user(self, username, password, email=None):
        user_id = str(uuid.uuid4())
        
        for existing_user in self.users.values():
            if existing_user['username'].lower() == username.lower():
                return False, "Username already exists"
        
        free_plan = self.vip_manager.get_plan('free')
        
        avatar_data = generate_default_avatar(username)
        avatar_filename = f"{user_id}.png"
        avatar_path = os.path.join(PROFILE_PICS_FOLDER, avatar_filename)
        
        with open(avatar_path, 'wb') as f:
            f.write(avatar_data)
        
        self.users[user_id] = {
            'id': user_id,
            'username': username,
            'password': self.hash_password(password),
            'email': email,
            'is_vip': False,
            'vip_plan': 'free',
            'vip_expiry': (datetime.now() + timedelta(days=30)).isoformat(),
            'max_servers': free_plan['max_servers'],
            'created_at': datetime.now().isoformat(),
            'last_login': datetime.now().isoformat(),
            'balance': 0.0,
            'total_servers_created': 0,
            'profile_pic': avatar_filename,
            'theme': 'light',
            'language': 'en',
            'timezone': 'UTC',
            'custom_css': '',
            'is_admin': False
        }
        
        self.save_users()
        return True, user_id
    
    def verify_user(self, username, password):
        for user_id, user in self.users.items():
            if user['username'].lower() == username.lower():
                if user['password'] == self.hash_password(password):
                    user['last_login'] = datetime.now().isoformat()
                    self.save_users()
                    return True, user_id
        return False, None
    
    def get_user(self, user_id):
        return self.users.get(user_id)
    
    def update_user(self, user_id, updates):
        if user_id in self.users:
            self.users[user_id].update(updates)
            self.save_users()
            return True
        return False
    
    def is_vip_expired(self, user_id):
        user = self.get_user(user_id)
        if not user or not user.get('vip_expiry'):
            return True
        
        try:
            expiry_date = datetime.fromisoformat(user['vip_expiry'])
            return datetime.now() > expiry_date
        except:
            return True
    
    def check_and_downgrade(self, user_id):
        user = self.get_user(user_id)
        if not user:
            return
        
        if self.is_vip_expired(user_id) and user.get('vip_plan') != 'free':
            free_plan = self.vip_manager.get_plan('free')
            user['is_vip'] = False
            user['vip_plan'] = 'free'
            user['max_servers'] = free_plan['max_servers']
            user.pop('custom_max_servers', None)
            user['vip_expiry'] = (datetime.now() + timedelta(days=30)).isoformat()
            self.save_users()
    
    def get_all_users(self):
        return self.users
    
    def set_vip_plan(self, user_id, plan_id):
        user = self.get_user(user_id)
        if not user:
            return False, "User not found"
        
        return self.vip_manager.activate_vip(user, plan_id)

user_manager = UserManager()

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        user = user_manager.get_user(session['user_id'])
        if not user or not user.get('is_admin', False):
            return "Admin access required", 403
        return f(*args, **kwargs)
    return decorated_function

class ServerManager:
    def __init__(self):
        self.servers_file = 'servers.json'
        self.load_servers()
    
    def load_servers(self):
        if os.path.exists(self.servers_file):
            with open(self.servers_file, 'r') as f:
                self.servers = json.load(f)
        else:
            self.servers = {}
    
    def save_servers(self):
        with open(self.servers_file, 'w') as f:
            json.dump(self.servers, f, indent=4)
    
    def get_user_servers(self, user_id):
        user_servers = {}
        for server_id, server in self.servers.items():
            if server.get('user_id') == user_id:
                user_servers[server_id] = server
        return user_servers
    
    def get_user_server_count(self, user_id):
        return len(self.get_user_servers(user_id))
    
    def can_create_server(self, user_id):
        user_manager.check_and_downgrade(user_id)
        user = user_manager.get_user(user_id)
        if not user:
            return False
        
        current_count = self.get_user_server_count(user_id)
        max_servers = user.get('max_servers', 4)
        
        return current_count < max_servers
    
    def create_server(self, name, expiry_date, zip_file, user_id):
        if not self.can_create_server(user_id):
            user = user_manager.get_user(user_id)
            max_servers = user.get('max_servers', 4) if user else 4
            return None, f"Server limit reached. You can only create {max_servers} servers."
        
        server_id = str(uuid.uuid4())
        server_path = os.path.join(SERVERS_FOLDER, server_id)
        log_path = os.path.join(LOGS_FOLDER, server_id)
        os.makedirs(server_path, exist_ok=True)
        os.makedirs(log_path, exist_ok=True)
        
        with zipfile.ZipFile(zip_file, 'r') as zip_ref:
            zip_ref.extractall(server_path)
        
        # Auto-install dependencies from requirements.txt
        install_log_path = os.path.join(log_path, 'install.log')
        install_success, install_message, install_log = AutoInstaller.install_dependencies(
            server_path, 
            install_log_path
        )
        
        main_file = self.find_main_file(server_path)
        
        self.servers[server_id] = {
            'id': server_id,
            'name': name,
            'user_id': user_id,
            'expiry_date': expiry_date,
            'path': server_path,
            'log_path': log_path,
            'main_file': main_file,
            'status': 'stopped',
            'port': self.get_available_port(),
            'created_at': datetime.now().isoformat(),
            'install_success': install_success,
            'install_message': install_message,
            'install_log_path': install_log_path
        }
        
        user = user_manager.get_user(user_id)
        if user:
            user['total_servers_created'] = user.get('total_servers_created', 0) + 1
            user_manager.save_users()
        
        self.save_servers()
        return server_id, "Server created successfully"
    
    def find_main_file(self, server_path):
        possible_files = ['app.py', 'main.py', 'server.py', 'run.py', 'application.py', 'index.py', 'wsgi.py']
        
        for file in possible_files:
            if os.path.exists(os.path.join(server_path, file)):
                return file
        
        for root, dirs, files in os.walk(server_path):
            for file in files:
                if file.endswith('.py') and not file.startswith('.'):
                    return file
        
        return None
    
    def get_available_port(self):
        port = 50010
        while True:
            if not any(server.get('port') == port for server in self.servers.values()):
                return port
            port += 1
    
    def is_server_expired(self, server_id):
        if server_id not in self.servers:
            return True
        
        server = self.servers[server_id]
        try:
            expiry_date = datetime.fromisoformat(server['expiry_date'])
            return datetime.now() > expiry_date
        except:
            return True
    
    def get_python_command(self):
        if sys.platform.startswith('win'):
            return 'python'
        else:
            try:
                subprocess.check_call(['python3', '--version'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return 'python3'
            except:
                return 'python'
    
    def start_server(self, server_id):
        if server_id not in self.servers:
            return False, "Server not found"
        
        if self.is_server_expired(server_id):
            return False, "Server has expired. Please update the expiry date."
        
        server = self.servers[server_id]
        
        if server.get('type') == 'universal':
            return UniversalRunner.start(server_id)
        
        self.stop_server(server_id)
        
        server_path = server['path']
        main_file = server['main_file']
        
        if not main_file:
            return False, "No main Python file found in the server package."
        
        try:
            python_cmd = self.get_python_command()
            
            log_file = open(os.path.join(server['log_path'], 'server.log'), 'w')
            
            process = subprocess.Popen(
                [python_cmd, main_file],
                stdout=log_file,
                stderr=log_file,
                cwd=server_path,
                env=server_env(server),
                shell=False,
                preexec_fn=os.setsid if os.name != 'nt' else None
            )
            
            server_processes[server_id] = {
                'process': process,
                'log_file': log_file
            }
            
            server['status'] = 'running'
            server['started_at'] = datetime.now().isoformat()
            self.save_servers()
            
            time.sleep(3)
            if process.poll() is not None:
                log_file.close()
                server['status'] = 'stopped'
                self.save_servers()
                
                with open(os.path.join(server['log_path'], 'server.log'), 'r') as f:
                    error_log = f.read()
                
                return False, f"Server failed to start. Check server logs for details."
            
            return True, "Server started successfully"
            
        except Exception as e:
            print(f"Error starting server: {e}")
            return False, f"Error starting server: {str(e)}"
    
    def stop_server(self, server_id):
        if server_id in server_processes:
            process_info = server_processes[server_id]
            process_info['manual_stop'] = True
            process = process_info['process']
            log_file = process_info['log_file']
            
            try:
                if os.name == 'nt':
                    process.terminate()
                else:
                    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    if os.name == 'nt':
                        process.kill()
                    else:
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    process.wait()
            except Exception as e:
                print(f"Error stopping server: {e}")
            finally:
                if log_file:
                    log_file.close()
            
            del server_processes[server_id]
        
        if server_id in self.servers:
            self.servers[server_id]['status'] = 'stopped'
            if 'started_at' in self.servers[server_id]:
                del self.servers[server_id]['started_at']
            self.save_servers()
        
        return True
    
    def restart_server(self, server_id):
        self.stop_server(server_id)
        time.sleep(2)
        return self.start_server(server_id)
    
    def update_expiry_date(self, server_id, new_date):
        if server_id in self.servers:
            self.servers[server_id]['expiry_date'] = new_date
            self.save_servers()
            return True
        return False
    
    def delete_server(self, server_id):
        if server_id in self.servers:
            DomainManager.stop(server_id)
            self.stop_server(server_id)
            
            server_path = self.servers[server_id]['path']
            log_path = self.servers[server_id]['log_path']
            
            if os.path.exists(server_path):
                shutil.rmtree(server_path)
            if os.path.exists(log_path):
                shutil.rmtree(log_path)
            
            del self.servers[server_id]
            self.save_servers()
            
            return True
        return False
    
    def get_server_logs(self, server_id, lines=50):
        if server_id not in self.servers:
            return "Server not found"
        
        log_file_path = os.path.join(self.servers[server_id]['log_path'], 'server.log')
        
        if not os.path.exists(log_file_path):
            return "No logs available"
        
        try:
            with open(log_file_path, 'r') as f:
                all_lines = f.readlines()
                return ''.join(all_lines[-lines:])
        except Exception as e:
            return f"Error reading logs: {str(e)}"
    
    def get_install_logs(self, server_id):
        """Get dependency installation logs"""
        if server_id not in self.servers:
            return "Server not found"
        
        install_log_path = self.servers[server_id].get('install_log_path')
        if not install_log_path or not os.path.exists(install_log_path):
            return "No installation logs available"
        
        try:
            with open(install_log_path, 'r') as f:
                return f.read()
        except Exception as e:
            return f"Error reading installation logs: {str(e)}"
    
    def install_dependencies_now(self, server_id):
        """Manually install dependencies"""
        if server_id not in self.servers:
            return False, "Server not found", ""
        if self.servers[server_id].get('type') == 'universal':
            return UniversalRunner.manual_install_requirements(server_id)
        
        server_path = self.servers[server_id]['path']
        install_log_path = os.path.join(self.servers[server_id]['log_path'], 'install_manual.log')
        
        success, message, log_content = AutoInstaller.install_dependencies(
            server_path,
            install_log_path
        )
        
        self.servers[server_id]['install_success'] = success
        self.servers[server_id]['install_message'] = message
        self.servers[server_id]['install_log_path'] = install_log_path
        self.save_servers()
        
        return success, message, log_content
    
    def install_specific_package(self, server_id, package_name):
        """Install a specific package"""
        if server_id not in self.servers:
            return False, "Server not found", ""
        if self.servers[server_id].get('type') == 'universal':
            return UniversalRunner.manual_install_packages(server_id, package_name)
        
        server_path = self.servers[server_id]['path']
        install_log_path = os.path.join(self.servers[server_id]['log_path'], 'install_manual.log')
        
        success, message, log_content = AutoInstaller.check_and_install_packages(
            server_path,
            [package_name],
            install_log_path
        )
        
        return success, message, log_content
    
    def get_server_files(self, server_id):
        if server_id not in self.servers:
            return []
        
        server_path = self.servers[server_id]['path']
        files = []
        
        for root, dirs, filenames in os.walk(server_path):
            dirs[:] = [d for d in dirs if d != '__pycache__' and not d.startswith('.')]
            for filename in filenames:
                if not filename.startswith('.'):
                    file_path = os.path.join(root, filename)
                    relative_path = os.path.relpath(file_path, server_path)
                    files.append(relative_path)
        
        return files
    
    def get_file_content(self, server_id, file_path):
        if server_id not in self.servers:
            return None
        
        server_path = self.servers[server_id]['path']
        root = os.path.realpath(server_path)
        full_path = os.path.realpath(os.path.join(root, file_path))
        if not full_path.startswith(root + os.sep):
            return None
        
        if os.path.exists(full_path) and os.path.isfile(full_path):
            try:
                with open(full_path, 'r', encoding='utf-8') as f:
                    return f.read()
            except:
                try:
                    with open(full_path, 'r', encoding='latin-1') as f:
                        return f.read()
                except:
                    return "Unable to read file content"
        
        return None
    
    def save_file_content(self, server_id, file_path, content):
        if server_id not in self.servers:
            return False
        
        server_path = self.servers[server_id]['path']
        root = os.path.realpath(server_path)
        full_path = os.path.realpath(os.path.join(root, file_path))
        if not full_path.startswith(root + os.sep):
            return False
        
        if os.path.exists(full_path) and os.path.isfile(full_path):
            try:
                with open(full_path, 'w', encoding='utf-8') as f:
                    f.write(content)
                
                if self.servers[server_id]['status'] == 'running':
                    self.restart_server(server_id)
                
                return True
            except Exception as e:
                print(f"Error saving file: {e}")
                return False
        
        return False
    
    def execute_command(self, server_id, command):
        if server_id not in self.servers:
            return False, "Server not found"
        
        server_path = self.servers[server_id]['path']
        
        try:
            result = subprocess.run(
                command,
                shell=True,
                cwd=server_path,
                env=server_env(self.servers[server_id]),
                capture_output=True,
                text=True,
                timeout=30
            )
            
            return True, {
                'stdout': result.stdout,
                'stderr': result.stderr,
                'returncode': result.returncode
            }
        except subprocess.TimeoutExpired:
            return False, "Command timed out"
        except Exception as e:
            return False, f"Error executing command: {str(e)}"

server_manager = ServerManager()

# ======================================================================
# ⚡ ALL SCRIPT RUN — universal runner
#    Any ZIP (Python / Node.js / PHP / Shell / static HTML) -> extract,
#    auto-install packages (pip / npm), run bots & websites, and
#    auto-fix "No module named X" crashes while the script is running.
# ======================================================================
import ast
import importlib
import importlib.util
import shlex

_universal_save_lock = threading.Lock()

SKIP_SCAN_DIRS = {
    '__pycache__', 'node_modules', 'venv', '.venv', 'env', '.git', 'site-packages',
    '.idea', '.vscode', 'dist', 'build', '.mypy_cache', '.pytest_cache'
}

# import-name -> PyPI package name (only the ones that differ)
PYPI_NAME_MAP = {
    'cv2': 'opencv-python-headless', 'PIL': 'Pillow', 'bs4': 'beautifulsoup4',
    'yaml': 'PyYAML', 'sklearn': 'scikit-learn', 'skimage': 'scikit-image',
    'telegram': 'python-telegram-bot', 'telebot': 'pyTelegramBotAPI',
    'discord': 'discord.py', 'dotenv': 'python-dotenv', 'Crypto': 'pycryptodome',
    'Cryptodome': 'pycryptodomex', 'jwt': 'PyJWT', 'dateutil': 'python-dateutil',
    'serial': 'pyserial', 'usb': 'pyusb', 'magic': 'python-magic',
    'docx': 'python-docx', 'pptx': 'python-pptx', 'fitz': 'PyMuPDF',
    'git': 'GitPython', 'OpenSSL': 'pyOpenSSL', 'telethon': 'Telethon',
    'flask_cors': 'flask-cors', 'flask_sqlalchemy': 'Flask-SQLAlchemy',
    'flask_login': 'Flask-Login', 'flask_socketio': 'Flask-SocketIO',
    'flask_migrate': 'Flask-Migrate', 'flask_wtf': 'Flask-WTF',
    'flask_limiter': 'Flask-Limiter', 'flask_jwt_extended': 'Flask-JWT-Extended',
    'flask_session': 'Flask-Session', 'flask_mail': 'Flask-Mail',
    'socks': 'PySocks', 'nacl': 'PyNaCl', 'attr': 'attrs', 'bson': 'pymongo',
    'mysql': 'mysql-connector-python', 'psycopg2': 'psycopg2-binary',
    'zmq': 'pyzmq', 'Xlib': 'python-xlib', 'tgcrypto': 'TgCrypto',
    'yt_dlp': 'yt-dlp', 'speech_recognition': 'SpeechRecognition',
    'gtts': 'gTTS', 'requests_html': 'requests-html',
    'undetected_chromedriver': 'undetected-chromedriver',
    'Levenshtein': 'python-Levenshtein', 'ruamel': 'ruamel.yaml',
    'slugify': 'python-slugify', 'markdown': 'Markdown', 'jose': 'python-jose',
    'multipart': 'python-multipart', 'engineio': 'python-engineio',
    'socketio': 'python-socketio', 'ldap': 'python-ldap', 'pymysql': 'PyMySQL',
    'pkg_resources': 'setuptools', 'fake_useragent': 'fake-useragent',
    'pyaudio': 'PyAudio', 'googleapiclient': 'google-api-python-client',
    'google_auth_oauthlib': 'google-auth-oauthlib', 'vk_api': 'vk-api',
    'jinja2': 'Jinja2', 'markupsafe': 'MarkupSafe', 'werkzeug': 'Werkzeug',
    'flask': 'Flask', 'sqlalchemy': 'SQLAlchemy', 'cairosvg': 'CairoSVG',
}

# Generic names that are almost always the project's own modules — never pip-install these
GENERIC_LOCAL_NAMES = {
    'config', 'settings', 'utils', 'util', 'helpers', 'helper', 'database', 'db',
    'models', 'model', 'constants', 'const', 'keys', 'main', 'app', 'bot', 'handlers',
    'commands', 'core', 'common', 'tools', 'lib', 'api', 'client', 'server', 'data',
    'test', 'tests', 'src', 'cogs', 'modules', 'plugins', 'functions', 'services',
    'keyboards', 'states', 'middlewares', 'filters', 'loader', 'misc', 'start', 'run',
    'index', 'base', 'errors', 'credentials', 'secret', 'info', 'menu', 'admin',
    'user', 'users', 'bots', 'scripts', 'script', 'text', 'texts', 'buttons',
    'markups', 'tasks', 'jobs', 'events', 'listeners', 'web', 'panel', 'dashboard',
    'extensions', 'storage', 'cache', 'session', 'sessions', 'logger', 'log', 'logs',
}

PY_ENTRY_NAMES = ['main.py', 'app.py', 'bot.py', 'server.py', 'run.py', 'start.py',
                  'index.py', 'application.py', '__main__.py']


class UniversalRunner:
    """Run any uploaded script project (Python, Node, PHP, shell, static HTML)."""

    # ---------------------------------------------------------- helpers
    @staticmethod
    def _save():
        with _universal_save_lock:
            for _ in range(5):
                try:
                    server_manager.save_servers()
                    return
                except RuntimeError:  # dict changed size during iteration
                    time.sleep(0.05)

    @staticmethod
    def _log(log_file, msg):
        try:
            with open(log_file, 'a', encoding='utf-8', errors='replace') as f:
                f.write(str(msg).rstrip('\n') + '\n')
        except Exception:
            pass

    @staticmethod
    def _tail(log_file, max_bytes=20000):
        try:
            with open(log_file, 'rb') as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - max_bytes))
                return f.read().decode('utf-8', errors='replace')
        except Exception:
            return ''

    @staticmethod
    def _join(parts):
        if os.name == 'nt':
            return subprocess.list2cmdline(parts)
        return ' '.join(shlex.quote(p) for p in parts)

    # ---------------------------------------------------------- extract
    @staticmethod
    def safe_extract(zip_path, dest, on_progress=None):
        dest_abs = os.path.abspath(dest)
        with zipfile.ZipFile(zip_path) as zf:
            members = zf.infolist()
            total = max(len(members), 1)
            for i, member in enumerate(members, 1):
                if on_progress:
                    on_progress(i, total)
                name = member.filename.replace('\\', '/')
                if name.startswith('__MACOSX/') or name.endswith('.DS_Store'):
                    continue
                target = os.path.abspath(os.path.join(dest_abs, name))
                if not (target == dest_abs or target.startswith(dest_abs + os.sep)):
                    continue  # zip-slip protection
                if name.endswith('/') or member.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(member) as src, open(target, 'wb') as out:
                    shutil.copyfileobj(src, out)
                if (member.external_attr >> 16) & 0o111:
                    try:
                        os.chmod(target, os.stat(target).st_mode | 0o111)
                    except Exception:
                        pass

    @staticmethod
    def flatten_single_folder(path):
        """If the zip contained one top-level folder, move its contents up."""
        for _ in range(3):
            entries = [e for e in os.listdir(path) if e not in ('__MACOSX', '.DS_Store')]
            if len(entries) == 1 and os.path.isdir(os.path.join(path, entries[0])):
                inner = os.path.join(path, entries[0])
                tmp = path.rstrip(os.sep) + '__flat_' + uuid.uuid4().hex[:6]
                os.rename(inner, tmp)
                for e in os.listdir(path):
                    full = os.path.join(path, e)
                    shutil.rmtree(full) if os.path.isdir(full) else os.remove(full)
                for e in os.listdir(tmp):
                    shutil.move(os.path.join(tmp, e), os.path.join(path, e))
                os.rmdir(tmp)
            else:
                break

    # ---------------------------------------------------------- detect
    @staticmethod
    def find_python_entry(path):
        best = None
        base_depth = path.rstrip(os.sep).count(os.sep)
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d not in SKIP_SCAN_DIRS and not d.startswith('.')]
            depth = root.rstrip(os.sep).count(os.sep) - base_depth
            if depth > 3:
                dirs[:] = []
                continue
            for f in files:
                if (not f.endswith('.py') or f.startswith('.') or f.startswith('test_')
                        or f in ('setup.py', 'conftest.py')):
                    continue
                full = os.path.join(root, f)
                known = f in PY_ENTRY_NAMES
                guard = False
                try:
                    with open(full, encoding='utf-8', errors='ignore') as fh:
                        guard = '__main__' in fh.read(200000)
                except Exception:
                    pass
                key = (0 if known else 1, depth, 0 if guard else 1,
                       PY_ENTRY_NAMES.index(f) if known else 99, full)
                if best is None or key < best[0]:
                    best = (key, os.path.relpath(full, path))
        if not best:
            return None
        return best[1], best[0][0] == 0, best[0][1]


    NODE_ENTRY_NAMES = ['index.js', 'bot.js', 'app.js', 'server.js', 'main.js', 'start.js',
                        'run.js', 'src/index.js']
    JS_EXT = ('.js', '.mjs', '.cjs')

    @staticmethod
    def _start_script_target_missing(pkg_dir, start_cmd):
        """True when package.json "start" is `node <file>` but <file> does not exist."""
        m = re.search(r'\bnode(?:mon)?\s+((?:-\S+\s+)*)([^\s&|;]+)', start_cmd or '')
        if not m:
            return False
        target = m.group(2)
        if target.startswith('-'):
            return False
        return not os.path.exists(os.path.join(pkg_dir, target))

    @staticmethod
    def _pick_loose_js(root):
        """Pick the most likely entry among ANY .js files of a folder (any file name)."""
        best = None
        try:
            names = os.listdir(root)
        except Exception:
            return None
        for f in names:
            full = os.path.join(root, f)
            if not os.path.isfile(full) or not f.endswith(UniversalRunner.JS_EXT):
                continue
            low = f.lower()
            if (low.endswith('.min.js') or '.config.' in low or f.startswith('.')
                    or low.startswith(('test', 'jest', 'webpack', 'eslint', 'babel', 'gulpfile',
                                       'gruntfile', 'rollup', 'vite'))):
                continue
            score = 3
            try:
                with open(full, encoding='utf-8', errors='ignore') as fh:
                    code = fh.read(300000)
                if re.search(r'\.listen\(|\.launch\(|startPolling|\.login\(|setInterval|createServer|'
                             r'new Telegraf|TelegramBot|new Client\(|\.connect\(', code):
                    score = 0
                elif re.search(r'\brequire\(|^\s*import\s', code, re.M):
                    score = 1
                else:
                    score = 2
                size = len(code)
            except Exception:
                size = 0
            key = (score, -size, f)
            if best is None or key < best[0]:
                best = (key, f)
        return best[1] if best else None

    @staticmethod
    def find_node_project(path):
        """Find a runnable Node project: project root first, then sub-folders (depth <= 2).
        Returns (cwd_rel, cmd, entry) or None. Works with ANY .js file name."""
        j = UniversalRunner._join
        node = shutil.which('node') or 'node'
        base_depth = path.rstrip(os.sep).count(os.sep)
        found = []
        for root, dirs, files in os.walk(path):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_SCAN_DIRS and not d.startswith('.'))
            depth = root.rstrip(os.sep).count(os.sep) - base_depth
            if depth > 2:
                dirs[:] = []
                continue
            if 'package.json' in files or any(f.endswith(UniversalRunner.JS_EXT) for f in files):
                found.append((depth, root))
        found.sort(key=lambda t: (t[0], t[1]))
        for depth, root in found:
            rel = os.path.relpath(root, path)
            rel = '' if rel == '.' else rel.replace(os.sep, '/')
            prefix = (rel + '/') if rel else ''
            pkg = {}
            pf = os.path.join(root, 'package.json')
            if os.path.isfile(pf):
                try:
                    with open(pf, encoding='utf-8', errors='ignore') as fh:
                        pkg = json.load(fh)
                except Exception:
                    pkg = {}
            start = (pkg.get('scripts') or {}).get('start')
            if start and not UniversalRunner._start_script_target_missing(root, start):
                return rel, 'npm start', ('npm start (' + rel + ')') if rel else 'npm start'
            cands = ([pkg['main']] if isinstance(pkg.get('main'), str) and pkg.get('main') else [])
            cands += UniversalRunner.NODE_ENTRY_NAMES
            for c in cands:
                if c.endswith('.py'):
                    continue
                if os.path.isfile(os.path.join(root, c)):
                    return rel, j([node, c]), prefix + c
            loose = UniversalRunner._pick_loose_js(root)
            if loose:
                return rel, j([node, loose]), prefix + loose
        return None

    @staticmethod
    def detect(path, custom_cmd='', port=0):
        """Return dict(type, cmd, cwd, entry) or None when nothing runnable is found."""
        j = UniversalRunner._join
        py = sys.executable

        if custom_cmd:
            return {'type': 'custom', 'cmd': custom_cmd, 'cwd': '', 'entry': custom_cmd}

        # Procfile (web / worker / bot)
        pf = os.path.join(path, 'Procfile')
        if os.path.isfile(pf):
            cmds = {}
            with open(pf, encoding='utf-8', errors='ignore') as fh:
                for line in fh:
                    line = line.strip()
                    if ':' in line and not line.startswith('#'):
                        k, v = line.split(':', 1)
                        cmds[k.strip()] = v.strip()
            if len(cmds) > 1:
                # several lines in Procfile -> run ALL of them together (like Railway / Heroku)
                combined = ' & '.join('( ' + v + ' )' for v in cmds.values()) + ' & wait'
                return {'type': 'procfile', 'cmd': combined, 'cwd': '',
                        'entry': 'Procfile (all: ' + ', '.join(cmds) + ')'}
            for key in ('web', 'worker', 'bot'):
                if cmds.get(key):
                    return {'type': 'procfile', 'cmd': cmds[key], 'cwd': '',
                            'entry': f'Procfile ({key})'}
            if cmds:
                k = next(iter(cmds))
                return {'type': 'procfile', 'cmd': cmds[k], 'cwd': '', 'entry': f'Procfile ({k})'}

        py_entry = UniversalRunner.find_python_entry(path)

        def python_result():
            rel = py_entry[0].replace(os.sep, '/')
            return {'type': 'python', 'cmd': j([py, '-u', os.path.basename(rel)]),
                    'cwd': os.path.dirname(rel), 'entry': rel}

        # Python project with a well-known entry file in the root
        if py_entry and py_entry[1] and py_entry[2] == 0:
            return python_result()

        # Node.js  (any .js file name, root or sub-folder)
        node_proj = UniversalRunner.find_node_project(path)
        if node_proj and (os.path.isfile(os.path.join(path, 'package.json')) or not py_entry):
            cwd_rel, cmd, entry = node_proj
            return {'type': 'node', 'cmd': cmd, 'cwd': cwd_rel, 'entry': entry}

        if py_entry:
            return python_result()

        # PHP (index.php, or any .php file in the root)
        try:
            root_files = sorted(os.listdir(path))
        except Exception:
            root_files = []
        php_files = [f for f in root_files if f.endswith('.php')]
        if php_files:
            entry = 'index.php' if 'index.php' in php_files else php_files[0]
            router = '' if entry == 'index.php' else ' ' + shlex.quote(entry)
            return {'type': 'php', 'cmd': f'php -S 0.0.0.0:{port}{router}', 'cwd': '', 'entry': entry}

        # Shell (known names first, then any .sh in the root)
        sh_files = [f for f in root_files if f.endswith('.sh')]
        for sh in ('start.sh', 'run.sh', 'main.sh', 'bot.sh'):
            if sh in sh_files:
                return {'type': 'shell', 'cmd': f'bash {sh}', 'cwd': '', 'entry': sh}
        if sh_files:
            return {'type': 'shell', 'cmd': 'bash ' + shlex.quote(sh_files[0]), 'cwd': '', 'entry': sh_files[0]}

        if os.path.isfile(os.path.join(path, 'index.html')):
            return {'type': 'static', 'cmd': j([py, '-m', 'http.server', str(port), '--bind', '0.0.0.0']),
                    'cwd': '', 'entry': 'index.html'}

        return None

    # ---------------------------------------------------------- pip / npm
    @staticmethod
    def pip_install(args, cwd, log_file, timeout=900, on_line=None):
        """pip install with live output (written to log_file, optional on_line callback)."""
        base = [sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check']
        for extra in ([], ['--break-system-packages']):
            cmd = base + extra + args
            UniversalRunner._log(log_file, '$ pip install ' + ' '.join(extra + args))
            try:
                proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True, bufsize=1)
            except Exception as e:
                UniversalRunner._log(log_file, f'pip error: {e}')
                return False
            timer = threading.Timer(timeout, proc.kill)
            timer.start()
            out_lines = []
            try:
                for line in proc.stdout:
                    out_lines.append(line)
                    UniversalRunner._log(log_file, line)
                    if on_line:
                        try:
                            on_line(line)
                        except Exception:
                            pass
                proc.wait()
            finally:
                timer.cancel()
            if proc.returncode == 0:
                return True
            if 'externally-managed-environment' not in ''.join(out_lines):
                return False
        return False

    @staticmethod
    def npm_install(args, cwd, log_file, timeout=900):
        ensure_node()
        npm = shutil.which('npm')
        if not npm:
            UniversalRunner._log(log_file, '⚠️ npm is not installed on this host (Node.js needed).')
            return False
        cmd = [npm, 'install', '--no-audit', '--no-fund'] + args
        UniversalRunner._log(log_file, '$ ' + ' '.join(cmd[1:]))
        try:
            p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                               shell=(os.name == 'nt'))
        except Exception as e:
            UniversalRunner._log(log_file, f'❌ npm error: {e}')
            return False
        UniversalRunner._log(log_file, ((p.stdout or '') + (p.stderr or ''))[-1200:])
        return p.returncode == 0

    @staticmethod
    def _normalize_requirements(req_path):
        """Windows `pip freeze > requirements.txt` writes UTF-16 — convert to UTF-8."""
        try:
            with open(req_path, 'rb') as f:
                raw = f.read()
            if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
                text = raw.decode('utf-16')
            elif raw.startswith(b'\xef\xbb\xbf'):
                text = raw.decode('utf-8-sig')
            else:
                return
            with open(req_path, 'w', encoding='utf-8') as f:
                f.write(text)
        except Exception:
            pass

    @staticmethod
    def resolve_pypi(full_name):
        parts = full_name.split('.')
        top = parts[0]
        if top == 'google':
            sub = parts[1] if len(parts) > 1 else ''
            if sub == 'cloud' and len(parts) > 2:
                return 'google-cloud-' + parts[2].replace('_', '-')
            return {'generativeai': 'google-generativeai', 'genai': 'google-genai',
                    'protobuf': 'protobuf', 'auth': 'google-auth',
                    'oauth2': 'google-auth'}.get(sub)
        if top in GENERIC_LOCAL_NAMES:
            return None
        return PYPI_NAME_MAP.get(top, top)

    @staticmethod
    def find_missing_modules(path):
        """Scan every .py file, return {pip_name: import_name} for modules not installed."""
        mods, local = set(), set()
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d not in SKIP_SCAN_DIRS]
            local.update(dirs)
            for f in files:
                if not f.endswith('.py'):
                    continue
                local.add(f[:-3])
                try:
                    with open(os.path.join(root, f), encoding='utf-8', errors='ignore') as fh:
                        tree = ast.parse(fh.read())
                except Exception:
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for a in node.names:
                            mods.add(a.name)
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        mods.add(node.module)
        stdlib = set(getattr(sys, 'stdlib_module_names', ())) | set(sys.builtin_module_names)
        importlib.invalidate_caches()
        result = {}
        for full in sorted(mods):
            top = full.split('.')[0]
            if top in stdlib or top in local:
                continue
            check = '.'.join(full.split('.')[:2]) if top == 'google' else top
            try:
                if importlib.util.find_spec(check) is not None:
                    continue
            except (ImportError, ValueError, AttributeError):
                pass
            pip_name = UniversalRunner.resolve_pypi(full)
            if pip_name:
                result[pip_name] = full
        return result

    # ---------------------------------------------------------- setup (background, with progress)
    @staticmethod
    def _progress(srv, pct, msg):
        srv['progress'] = max(1, min(100, int(pct)))
        srv['progress_msg'] = msg

    @staticmethod
    def _setup_thread(server_id, zip_path):
        srv = server_manager.servers.get(server_id)
        if not srv:
            return
        P = UniversalRunner._progress
        path, log_file = srv['path'], srv['install_log_path']
        failed = []
        try:
            UniversalRunner._log(log_file, f"ALL SCRIPT RUN - setting up '{srv['name']}'")

            # 1) extract  (1% -> 20%)
            P(srv, 1, 'Starting...')
            def on_extract(i, total):
                P(srv, 1 + 19 * i / total, f'Extracting files... ({i}/{total})')
            UniversalRunner.safe_extract(zip_path, path, on_extract)
            UniversalRunner.flatten_single_folder(path)
            UniversalRunner._log(log_file, 'ZIP extracted.')

            # 2) detect  (20% -> 25%)
            P(srv, 22, 'Detecting project type...')
            det = UniversalRunner.detect(path, srv.get('custom_cmd', ''), srv['port'])
            if det:
                srv.update({'project_type': det['type'], 'run_cmd': det['cmd'],
                            'run_cwd': det.get('cwd', ''), 'main_file': det['entry']})
                UniversalRunner._log(log_file, f"Detected: {det['type']} -> {det['entry']}")
            else:
                UniversalRunner._log(log_file, 'No runnable file detected (add a custom start command when creating).')
            UniversalRunner._save()
            ptype = srv.get('project_type')

            # 3) requirements.txt  (25% -> 85%)
            req = os.path.join(path, 'requirements.txt')
            if ptype != 'node' and os.path.isfile(req) and os.path.getsize(req) > 0:
                UniversalRunner._normalize_requirements(req)
                with open(req, encoding='utf-8', errors='ignore') as fh:
                    lines = [l.strip() for l in fh]
                reqs = [l for l in lines if l and not l.startswith('#') and not l.startswith('-')]
                P(srv, 25, 'Downloading requirements.txt packages...')
                UniversalRunner._log(log_file, f'requirements.txt found ({len(reqs)} packages)')
                counter = {'n': 0}
                def on_line(line):
                    if line.startswith('Collecting '):
                        counter['n'] += 1
                        frac = min(counter['n'] / max(len(reqs), 1), 1.0)
                        P(srv, 25 + 55 * frac, 'Downloading: ' + line.strip()[11:60])
                    elif line.startswith('Installing collected'):
                        P(srv, 82, 'Installing packages...')
                if not UniversalRunner.pip_install(['-r', 'requirements.txt'], path, log_file, on_line=on_line):
                    UniversalRunner._log(log_file, 'Bulk install failed - trying package by package...')
                    for idx, line in enumerate(reqs, 1):
                        P(srv, 25 + 60 * idx / max(len(reqs), 1), f'Installing {line[:40]} ({idx}/{len(reqs)})')
                        if not UniversalRunner.pip_install([line], path, log_file):
                            failed.append(line)
            else:
                UniversalRunner._log(log_file, 'No requirements.txt - nothing to download for Python.')

            # 4) package.json  (85% -> 97%)
            npm_dir = os.path.join(path, srv.get('run_cwd') or '') if ptype == 'node' else path
            if os.path.isfile(os.path.join(npm_dir, 'package.json')) and ptype in ('node', 'custom', 'procfile'):
                P(srv, 86, 'Downloading Node.js packages (npm install)...')
                if not UniversalRunner.npm_install([], npm_dir, log_file):
                    failed.append('npm install')

            P(srv, 98, 'Finishing...')
            if failed:
                srv['install_success'] = False
                srv['install_message'] = 'Some packages failed: ' + ', '.join(failed[:5])
            else:
                srv['install_success'] = True
                srv['install_message'] = 'Setup finished successfully.'
            UniversalRunner._log(log_file, srv['install_message'])
        except Exception as e:
            srv['install_success'] = False
            srv['install_message'] = f'Setup error: {e}'
            UniversalRunner._log(log_file, f'Setup error: {e}')
        finally:
            try:
                if os.path.exists(zip_path):
                    os.remove(zip_path)
            except Exception:
                pass
            P(srv, 100, 'Done')
            srv['phase'] = 'ready'
            UniversalRunner._save()

    # ---------------------------------------------------------- create
    @staticmethod
    def create(name, expiry_date, zip_path, user_id, custom_cmd=''):
        def fail(msg):
            if os.path.exists(zip_path):
                os.remove(zip_path)
            return None, msg
        if not server_manager.can_create_server(user_id):
            user = user_manager.get_user(user_id)
            max_servers = user.get('max_servers', 4) if user else 4
            return fail(f'Server limit reached. You can only create {max_servers} servers.')
        if not zipfile.is_zipfile(zip_path):
            return fail('This is not a valid ZIP file.')

        server_id = str(uuid.uuid4())
        server_path = os.path.join(SERVERS_FOLDER, server_id)
        log_path = os.path.join(LOGS_FOLDER, server_id)
        os.makedirs(server_path, exist_ok=True)
        os.makedirs(log_path, exist_ok=True)

        port = server_manager.get_available_port()
        server_manager.servers[server_id] = {
            'id': server_id,
            'name': name,
            'user_id': user_id,
            'expiry_date': expiry_date,
            'path': server_path,
            'log_path': log_path,
            'main_file': None,
            'status': 'stopped',
            'port': port,
            'created_at': datetime.now().isoformat(),
            'type': 'universal',
            'project_type': None,
            'run_cmd': None,
            'run_cwd': '',
            'custom_cmd': custom_cmd,
            'phase': 'installing',
            'progress': 1,
            'progress_msg': 'Starting...',
            'install_success': True,
            'install_message': 'Setup in progress...',
            'install_log_path': os.path.join(log_path, 'install.log'),
        }
        user = user_manager.get_user(user_id)
        if user:
            user['total_servers_created'] = user.get('total_servers_created', 0) + 1
            user_manager.save_users()
        UniversalRunner._save()

        threading.Thread(target=UniversalRunner._setup_thread,
                         args=(server_id, zip_path), daemon=True).start()
        return server_id, 'Server created.'

    # ---------------------------------------------------------- manual install (Packages page)
    @staticmethod
    def manual_install_packages(server_id, package_text):
        """Packages page: works for pip (Python) AND npm (Node).
        'npm install telegraf' / 'pip install flask' / plain names are all accepted."""
        srv = server_manager.servers[server_id]
        tokens = [t for t in re.split(r'[\s,]+', package_text.strip()) if t]
        force = None
        while tokens and tokens[0].lower() in ('npm', 'npx', 'yarn', 'pnpm', 'pip', 'pip3',
                                               'python', 'python3', '-m', 'install', 'i', 'add'):
            first = tokens.pop(0).lower()
            if first in ('npm', 'npx', 'yarn', 'pnpm'):
                force = 'npm'
            elif first in ('pip', 'pip3'):
                force = 'pip'
        bad = [t for t in tokens if not re.fullmatch(r'[A-Za-z0-9._\-\[\]=<>!~@/^]+', t) or t.startswith('-')]
        if not tokens or bad:
            return False, 'Invalid package name.', 'Invalid package name: ' + ', '.join(bad or [package_text])
        log_file = os.path.join(srv['log_path'], 'install_manual.log')
        open(log_file, 'w').close()
        use_npm = (force == 'npm') or (force is None and srv.get('project_type') == 'node')
        if use_npm:
            run_dir = os.path.join(srv['path'], srv.get('run_cwd') or '')
            if not os.path.isdir(run_dir):
                run_dir = srv['path']
            ok_all = UniversalRunner.npm_install(tokens, run_dir, log_file, timeout=900)
        else:
            ok_all = True
            for t in tokens:
                if not UniversalRunner.pip_install([t], srv['path'], log_file, timeout=600):
                    ok_all = False
        srv['install_log_path'] = log_file
        UniversalRunner._save()
        content = UniversalRunner._tail(log_file, 8000)
        return ok_all, ('Package installed.' if ok_all else 'Package install failed.'), content

    @staticmethod
    def manual_install_requirements(server_id):
        srv = server_manager.servers[server_id]
        path = srv['path']
        log_file = os.path.join(srv['log_path'], 'install_manual.log')
        open(log_file, 'w').close()
        ok = True
        req = os.path.join(path, 'requirements.txt')
        if os.path.isfile(req):
            UniversalRunner._normalize_requirements(req)
            ok = UniversalRunner.pip_install(['-r', 'requirements.txt'], path, log_file)
        else:
            UniversalRunner._log(log_file, 'No requirements.txt found.')
        if os.path.isfile(os.path.join(path, 'package.json')):
            ok = UniversalRunner.npm_install([], path, log_file) and ok
        srv['install_success'] = ok
        srv['install_message'] = 'Dependencies installed.' if ok else 'Some packages failed. See the log.'
        srv['install_log_path'] = log_file
        UniversalRunner._save()
        return ok, srv['install_message'], UniversalRunner._tail(log_file, 8000)

    # ---------------------------------------------------------- run
    @staticmethod
    def _spawn(server_id, fresh=True):
        srv = server_manager.servers[server_id]
        cmd = srv.get('run_cmd')
        if not cmd:
            raise RuntimeError('No start command')
        cwd = os.path.join(srv['path'], srv.get('run_cwd') or '')
        log_path = os.path.join(srv['log_path'], 'server.log')
        if fresh:
            open(log_path, 'w').close()                   # fresh log for every manual start
        log_file = open(log_path, 'a', encoding='utf-8', errors='replace')  # append: safe to clear later

        env = server_env(srv)
        log_file.write(f"[HOST] Starting: {cmd}   (PORT={srv['port']})\n")
        log_file.flush()

        proc = subprocess.Popen(
            cmd, shell=True, stdout=log_file, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, cwd=cwd, env=env,
            preexec_fn=os.setsid if os.name != 'nt' else None
        )
        server_processes[server_id] = {'process': proc, 'log_file': log_file}
        srv['status'] = 'running'
        srv['started_at'] = datetime.now().isoformat()
        UniversalRunner._save()
        threading.Thread(target=UniversalRunner._watch, args=(server_id, proc), daemon=True).start()
        return proc

    @staticmethod
    def _missing_from_log(tail, srv):
        m = re.findall(r"No module named ['\"]?([\w\.\-]+)['\"]?", tail)
        if m:
            full = m[-1]
            top = full.split('.')[0]
            cwd = os.path.join(srv['path'], srv.get('run_cwd') or '')
            if not (os.path.exists(os.path.join(cwd, top + '.py'))
                    or os.path.isdir(os.path.join(cwd, top))
                    or os.path.exists(os.path.join(srv['path'], top + '.py'))
                    or os.path.isdir(os.path.join(srv['path'], top))):
                return ('pip', full, UniversalRunner.resolve_pypi(full))
        n = re.findall(r"Cannot find module '([^']+)'", tail)
        if n and not n[-1].startswith(('.', '/')):
            name = n[-1]
            parts = name.split('/')
            pkg = '/'.join(parts[:2]) if name.startswith('@') else parts[0]
            return ('npm', name, pkg)
        return None

    @staticmethod
    def _watch(server_id, proc):
        """Wait for the process; when it stops, mark it stopped and explain a missing package in the log."""
        try:
            rc = proc.wait()
            info = server_processes.get(server_id)
            if not info or info.get('process') is not proc or info.get('manual_stop'):
                return
            srv = server_manager.servers.get(server_id)
            if not srv:
                return
            log_path = os.path.join(srv['log_path'], 'server.log')
            fix = UniversalRunner._missing_from_log(UniversalRunner._tail(log_path), srv)
            UniversalRunner._log(log_path, f'[HOST] Process exited with code {rc}')
            if fix:
                kind, mod, pkg = fix
                if kind == 'pip':
                    UniversalRunner._log(log_path,
                        f'[HOST] MISSING PACKAGE: {mod}  ->  open "Packages" and install: {pkg or mod}')
                else:
                    UniversalRunner._log(log_path,
                        f'[HOST] MISSING NODE PACKAGE: {mod}  ->  open "Packages" and run npm install {pkg}')
            info3 = server_processes.get(server_id)
            if info3 and info3.get('process') is proc:
                try:
                    info3['log_file'].close()
                except Exception:
                    pass
                server_processes.pop(server_id, None)
            srv['status'] = 'stopped'
            srv.pop('started_at', None)
            UniversalRunner._save()

            # AUTO-FIX: install the missing package, then start the script again (max 10 times per Start)
            if fix and srv.get('auto_fix_tries', 0) < 10:
                kind, mod, pkg = fix
                target = pkg if kind == 'npm' else (pkg or None)
                if target:
                    srv['auto_fix_tries'] = srv.get('auto_fix_tries', 0) + 1
                    UniversalRunner._log(log_path, f'[HOST] AUTO-FIX: installing {target} ...')
                    run_dir = os.path.join(srv['path'], srv.get('run_cwd') or '')
                    if not os.path.isdir(run_dir):
                        run_dir = srv['path']
                    if kind == 'pip':
                        ok = UniversalRunner.pip_install([target], run_dir, log_path, timeout=600)
                    else:
                        ok = UniversalRunner.npm_install([target], run_dir, log_path, timeout=600)
                    if ok and server_id not in server_processes:
                        UniversalRunner._log(log_path, f'[HOST] {target} installed - restarting the script...')
                        UniversalRunner._spawn(server_id, fresh=False)
                    else:
                        UniversalRunner._log(log_path, f'[HOST] AUTO-FIX failed for {target}. Install it manually from Packages.')
        except Exception as e:
            print(f'Watcher error for {server_id}: {e}')

    @staticmethod
    def start(server_id):
        srv = server_manager.servers[server_id]
        if srv.get('phase') == 'installing':
            return False, 'Setup is still running. Please wait until loading reaches 100%.'
        server_manager.stop_server(server_id)

        stale = False
        if srv.get('run_cmd') and not srv.get('custom_cmd') and srv.get('project_type') in ('node', 'python'):
            cwd0 = os.path.join(srv['path'], srv.get('run_cwd') or '')
            m0 = re.search(r'(?:node|python3?)\s+(?:-\S+\s+)*([^\s]+\.(?:js|mjs|cjs|py))\s*$', srv['run_cmd'].replace("'", ''))
            if m0 and not os.path.exists(os.path.join(cwd0, m0.group(1))):
                stale = True
        if not srv.get('run_cmd') or stale:
            det = UniversalRunner.detect(srv['path'], srv.get('custom_cmd', ''), srv['port'])
            if not det:
                return False, 'No runnable file found (main.py / app.py / bot.py / index.js / index.php ...).'
            srv.update({'project_type': det['type'], 'run_cmd': det['cmd'],
                        'run_cwd': det.get('cwd', ''), 'main_file': det['entry']})
        srv['auto_fix_tries'] = 0
        if srv.get('project_type') == 'node':
            ensure_node()
            node_dir = os.path.join(srv['path'], srv.get('run_cwd') or '')
            if (os.path.isfile(os.path.join(node_dir, 'package.json'))
                    and not os.path.isdir(os.path.join(node_dir, 'node_modules'))):
                if UniversalRunner.npm_install([], node_dir, srv['install_log_path']):
                    srv['install_success'] = True
                    srv['install_message'] = 'Dependencies installed.'
        try:
            UniversalRunner._spawn(server_id)
        except Exception as e:
            srv['status'] = 'stopped'
            UniversalRunner._save()
            return False, f'Error starting server: {e}'

        time.sleep(3)
        info = server_processes.get(server_id)
        if info is None or info['process'].poll() is not None:
            time.sleep(0.5)  # let the watcher write the hint into the log
            return False, 'Server stopped right after start. Open the Logs tab - if a package is missing, install it from Packages, press Refresh in Logs, then Start again.'
        return True, 'Server started successfully'


def check_expired_servers_and_vip():
    while True:
        try:
            for server_id, server in server_manager.servers.items():
                if server_manager.is_server_expired(server_id) and server['status'] == 'running':
                    print(f"Stopping expired server: {server['name']}")
                    DomainManager.stop(server_id)
                    server_manager.stop_server(server_id)
            
            for user_id, user in user_manager.users.items():
                user_manager.check_and_downgrade(user_id)
                
        except Exception as e:
            print(f"Error in expiry checker: {e}")
        
        time.sleep(30)

expiry_thread = threading.Thread(target=check_expired_servers_and_vip, daemon=True)
expiry_thread.start()

# HTML Templates
LOGIN_HTML = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Login - SR TECH HOSTING</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        :root {
            --bg-color: #f8f9fa;
            --card-bg: #ffffff;
            --text-color: #212529;
            --border-color: #dee2e6;
            --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
        }

        [data-theme="dark"] {
            --bg-color: #121212;
            --card-bg: #1e1e1e;
            --text-color: #e9ecef;
            --border-color: #343a40;
        }

        body {
            background-color: var(--bg-color);
            color: var(--text-color);
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            min-height: 100vh;
            display: flex;
            align-items: center;
        }
        .login-container {
            max-width: 400px;
            width: 100%;
            margin: 0 auto;
        }
        .card {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 15px;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
        }
        .btn-gradient {
            background: var(--primary-gradient);
            border: none;
            color: white;
        }
        .btn-gradient:hover {
            background: linear-gradient(135deg, #764ba2 0%, #667eea 100%);
            color: white;
        }
        .theme-toggle {
            background: none;
            border: none;
            color: var(--text-color);
            font-size: 1.2rem;
            cursor: pointer;
            position: absolute;
            top: 20px;
            right: 20px;
        }
    </style>
</head>
<body>
    <button class="theme-toggle" id="themeToggle">
        <i class="fas fa-moon"></i>
    </button>

    <div class="container">
        <div class="login-container">
            <div class="text-center mb-4">
                <h1 class="h3">
                    <i class="fas fa-server me-2"></i>
                    SR TECH HOSTING 
                </h1>
                <p class="text-muted">Sign in to your account</p>
            </div>

            <div class="card">
                <div class="card-body p-4">
                    {% with messages = get_flashed_messages(with_categories=true) %}
                        {% if messages %}
                            {% for category, message in messages %}
                                <div class="alert alert-{{ 'danger' if category == 'error' else 'success' }} alert-dismissible fade show">
                                    {{ message }}
                                    <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
                                </div>
                            {% endfor %}
                        {% endif %}
                    {% endwith %}

                    <form method="POST">
                        <div class="mb-3">
                            <label for="username" class="form-label">Username</label>
                            <input type="text" class="form-control" id="username" name="username" required 
                                   placeholder="Enter your username">
                        </div>
                        
                        <div class="mb-3">
                            <label for="password" class="form-label">Password</label>
                            <input type="password" class="form-control" id="password" name="password" required 
                                   placeholder="Enter your password">
                        </div>
                        
                        <div class="d-grid gap-2">
                            <button type="submit" class="btn btn-gradient btn-lg">
                                <i class="fas fa-sign-in-alt me-2"></i>Sign In
                            </button>
                        </div>
                    </form>

                    <div class="text-center mt-3">
                        <p class="mb-0">
                            Don't have an account? 
                            <a href="{{ url_for('register') }}" class="text-decoration-none">Create one</a>
                        </p>
                        <p class="mb-0 mt-2">
                            <a href="{{ url_for('forgot_password') }}" class="text-decoration-none">Forgot password?</a>
                        </p>
                    </div>
                </div>
            </div>

            <div class="text-center mt-3">
                <small class="text-muted">
                    <i class="fas fa-info-circle me-1"></i>
                    Free users get 1 server
                </small>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        const themeToggle = document.getElementById('themeToggle');
        const currentTheme = localStorage.getItem('theme') || 'light';
        
        document.documentElement.setAttribute('data-theme', currentTheme);
        updateThemeIcon(currentTheme);

        themeToggle.addEventListener('click', () => {
            const newTheme = currentTheme === 'light' ? 'dark' : 'light';
            document.documentElement.setAttribute('data-theme', newTheme);
            localStorage.setItem('theme', newTheme);
            updateThemeIcon(newTheme);
        });

        function updateThemeIcon(theme) {
            const icon = themeToggle.querySelector('i');
            icon.className = theme === 'light' ? 'fas fa-moon' : 'fas fa-sun';
        }
    </script>
</body>
</html>
'''

REGISTER_HTML = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Register - SR TECH HOSTING</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        :root {
            --bg-color: #f8f9fa;
            --card-bg: #ffffff;
            --text-color: #212529;
            --border-color: #dee2e6;
            --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
        }

        [data-theme="dark"] {
            --bg-color: #121212;
            --card-bg: #1e1e1e;
            --text-color: #e9ecef;
            --border-color: #343a40;
        }

        body {
            background-color: var(--bg-color);
            color: var(--text-color);
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            min-height: 100vh;
            display: flex;
            align-items: center;
        }
        .register-container {
            max-width: 500px;
            width: 100%;
            margin: 0 auto;
        }
        .card {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 15px;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
        }
        .btn-gradient {
            background: var(--primary-gradient);
            border: none;
            color: white;
        }
        .btn-gradient:hover {
            background: linear-gradient(135deg, #764ba2 0%, #667eea 100%);
            color: white;
        }
        .theme-toggle {
            background: none;
            border: none;
            color: var(--text-color);
            font-size: 1.2rem;
            cursor: pointer;
            position: absolute;
            top: 20px;
            right: 20px;
        }
    </style>
</head>
<body>
    <button class="theme-toggle" id="themeToggle">
        <i class="fas fa-moon"></i>
    </button>

    <div class="container">
        <div class="register-container">
            <div class="text-center mb-4">
                <h1 class="h3">
                    <i class="fas fa-user-plus me-2"></i>
                    Create Account
                </h1>
                <p class="text-muted">Join our SR TECH HOSTING platform</p>
            </div>

            <div class="card">
                <div class="card-body p-4">
                    {% with messages = get_flashed_messages(with_categories=true) %}
                        {% if messages %}
                            {% for category, message in messages %}
                                <div class="alert alert-{{ 'danger' if category == 'error' else 'success' }} alert-dismissible fade show">
                                    {{ message }}
                                    <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
                                </div>
                            {% endfor %}
                        {% endif %}
                    {% endwith %}

                    <form method="POST" id="registerForm">
                        <div class="mb-3">
                            <label for="username" class="form-label">Username</label>
                            <input type="text" class="form-control" id="username" name="username" required 
                                   placeholder="Choose a username" minlength="3" maxlength="20">
                            <div class="form-text">3-20 characters, letters and numbers only</div>
                        </div>
                        
                        <div class="mb-3">
                            <label for="password" class="form-label">Password</label>
                            <input type="password" class="form-control" id="password" name="password" required 
                                   placeholder="Create a strong password" minlength="6">
                            <div class="form-text">Minimum 6 characters</div>
                        </div>

                        <div class="mb-3">
                            <label for="confirm_password" class="form-label">Confirm Password</label>
                            <input type="password" class="form-control" id="confirm_password" name="confirm_password" required 
                                   placeholder="Confirm your password">
                        </div>
                        
                        <div class="mb-3">
                            <label for="email" class="form-label">Email (Optional)</label>
                            <input type="email" class="form-control" id="email" name="email" 
                                   placeholder="your@email.com">
                        </div>
                        
                        <div class="alert alert-info">
                            <h6><i class="fas fa-info-circle me-2"></i>Account Features:</h6>
                            <ul class="mb-0 small">
                                <li><strong>Free accounts get 1 server</strong></li>
                                <li>30 days server expiry</li>
                                <li>Full server management</li>
                                <li>File editor & terminal access</li>
                                <li>Auto dependency installer</li>
                                <li>VIP upgrades available</li>
                            </ul>
                        </div>
                        
                        <div class="d-grid gap-2">
                            <button type="submit" class="btn btn-gradient btn-lg" id="submitBtn">
                                <i class="fas fa-user-plus me-2"></i>Create Account
                            </button>
                            <a href="{{ url_for('login') }}" class="btn btn-outline-secondary">Back to Login</a>
                        </div>
                    </form>
                </div>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        const themeToggle = document.getElementById('themeToggle');
        const currentTheme = localStorage.getItem('theme') || 'light';
        
        document.documentElement.setAttribute('data-theme', currentTheme);
        updateThemeIcon(currentTheme);

        themeToggle.addEventListener('click', () => {
            const newTheme = currentTheme === 'light' ? 'dark' : 'light';
            document.documentElement.setAttribute('data-theme', newTheme);
            localStorage.setItem('theme', newTheme);
            updateThemeIcon(newTheme);
        });

        function updateThemeIcon(theme) {
            const icon = themeToggle.querySelector('i');
            icon.className = theme === 'light' ? 'fas fa-moon' : 'fas fa-sun';
        }

        document.getElementById('registerForm').addEventListener('submit', function(e) {
            const password = document.getElementById('password').value;
            const confirmPassword = document.getElementById('confirm_password').value;
            
            if (password !== confirmPassword) {
                e.preventDefault();
                alert('Passwords do not match');
                return;
            }
        });
    </script>
</body>
</html>
'''

INDEX_HTML = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>SR TECH HOSTING Control Panel</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        :root {
            --bg-color: #f8f9fa;
            --card-bg: #ffffff;
            --text-color: #212529;
            --border-color: #dee2e6;
            --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            --secondary-gradient: linear-gradient(135deg, #f093fb 0%, #f5576c 100%);
            --success-gradient: linear-gradient(135deg, #4facfe 0%, #00f2fe 100%);
            --warning-gradient: linear-gradient(135deg, #43e97b 0%, #38f9d7 100%);
            --danger-gradient: linear-gradient(135deg, #fa709a 0%, #fee140 100%);
        }

        [data-theme="dark"] {
            --bg-color: #121212;
            --card-bg: #1e1e1e;
            --text-color: #e9ecef;
            --border-color: #343a40;
        }

        body {
            background-color: var(--bg-color);
            color: var(--text-color);
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            transition: all 0.3s ease;
        }

        .navbar {
            background: var(--primary-gradient);
        }

        .card {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 15px;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
            transition: transform 0.3s ease;
            margin-bottom: 20px;
        }

        .card:hover {
            transform: translateY(-5px);
        }

        .server-card {
            border-left: 5px solid #667eea;
        }

        .status-running {
            border-left-color: #28a745 !important;
        }

        .status-stopped {
            border-left-color: #dc3545 !important;
        }

        .status-expired {
            border-left-color: #ffc107 !important;
        }

        .stats-card {
            background: var(--primary-gradient);
            color: white;
        }

        .btn-gradient {
            background: var(--primary-gradient);
            border: none;
            color: white;
        }

        .btn-gradient:hover {
            background: var(--secondary-gradient);
            color: white;
        }

        .user-info {
            background: var(--primary-gradient);
            color: white;
            padding: 15px;
            border-radius: 10px;
            margin-bottom: 20px;
        }

        .theme-toggle {
            background: none;
            border: none;
            color: white;
            font-size: 1.2rem;
            cursor: pointer;
        }

        .terminal {
            background-color: #1e1e1e;
            color: #00ff00;
            font-family: 'Courier New', monospace;
            padding: 15px;
            border-radius: 5px;
            height: 400px;
            overflow-y: auto;
            white-space: pre-wrap;
        }

        .file-editor {
            height: 400px;
            border: 1px solid var(--border-color);
            border-radius: 5px;
            font-family: 'Courier New', monospace;
            background-color: var(--card-bg);
            color: var(--text-color);
        }

        .progress {
            height: 10px;
            border-radius: 10px;
        }

        .file-list {
            max-height: 400px;
            overflow-y: auto;
        }

        .tab-content {
            border: 1px solid var(--border-color);
            border-top: none;
            border-radius: 0 0 5px 5px;
            padding: 15px;
            background-color: var(--card-bg);
        }

        .nav-tabs .nav-link {
            color: var(--text-color);
        }

        .nav-tabs .nav-link.active {
            background-color: var(--card-bg);
            border-color: var(--border-color) var(--border-color) var(--card-bg);
        }

        .search-replace-panel {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 5px;
            padding: 15px;
            margin-bottom: 15px;
        }

        .command-input {
            background-color: #1e1e1e;
            color: #00ff00;
            border: 1px solid #343a40;
            border-radius: 5px;
            font-family: 'Courier New', monospace;
        }

        .three-dots {
            cursor: pointer;
            padding: 5px 10px;
            border-radius: 5px;
            transition: background-color 0.2s;
        }

        .three-dots:hover {
            background-color: var(--border-color);
        }
        .user-avatar {
            width: 32px;
            height: 32px;
            border-radius: 50%;
            object-fit: cover;
        }
    </style>
</head>
<body>
    <nav class="navbar navbar-expand-lg navbar-dark">
        <div class="container">
            <a class="navbar-brand" href="/">
                <i class="fas fa-server me-2"></i>
                SR TECH HOSTING
            </a>
            <div class="navbar-nav ms-auto">
                <button class="theme-toggle nav-link" id="themeToggle">
                    <i class="fas fa-moon"></i>
                </button>
                <div class="nav-item dropdown">
                    <a class="nav-link dropdown-toggle" href="#" role="button" data-bs-toggle="dropdown">
                        <img src="/profile_pic/{{ user.id }}" class="user-avatar me-1" alt="{{ user.username }}">
                        {{ user.username }}
                    </a>
                    <ul class="dropdown-menu">
                        <li><span class="dropdown-item-text small">
                            <i class="fas fa-server me-2"></i>{{ user_servers_count }}/{{ user.max_servers }} servers<br>
                            <i class="fas fa-crown me-2"></i>{{ user.vip_plan|title }} Plan
                            {% if user.is_vip %}
                            <span class="badge bg-warning ms-1">VIP</span>
                            {% endif %}
                        </span></li>
                        <li><hr class="dropdown-divider"></li>
                        <li><a class="dropdown-item" href="/profile"><i class="fas fa-user me-2"></i>Profile Settings</a></li>
                        <li><a class="dropdown-item" href="/vip"><i class="fas fa-crown me-2"></i>VIP Plans</a></li>
                        {% if user.is_admin %}
                        <li><a class="dropdown-item" href="/admin"><i class="fas fa-shield-alt me-2"></i>Admin Panel</a></li>
                        {% endif %}
                        <li><a class="dropdown-item" href="/logout"><i class="fas fa-sign-out-alt me-2"></i>Logout</a></li>
                    </ul>
                </div>
            </div>
        </div>
    </nav>

    <div class="container mt-4">
        <!-- User Info Card -->
        <div class="user-info">
            <div class="row">
                <div class="col-md-6">
                    <h5 class="mb-1"><i class="fas fa-user me-2"></i>{{ user.username }}</h5>
                    <small>
                        <i class="fas fa-calendar me-1"></i>
                        Joined: {{ user.created_at[:10] }}
                        {% if user.email %}
                        <br><i class="fas fa-envelope me-1"></i>{{ user.email }}
                        {% endif %}
                    </small>
                </div>
                <div class="col-md-6 text-end">
                    <h5 class="mb-1">{{ user_servers_count }}/{{ user.max_servers }} Servers</h5>
                    <small>
                        {% if user.is_vip %}
                        <span class="badge bg-warning"><i class="fas fa-crown me-1"></i>{{ user.vip_plan|title }} VIP</span>
                        {% else %}
                        <span class="badge bg-secondary"><i class="fas fa-user me-1"></i>Free</span>
                        {% endif %}
                        <br>
                        <small>Total Created: {{ user.total_servers_created or 0 }}</small>
                    </small>
                </div>
            </div>
        </div>

        <div class="row">
            <div class="col-md-3">
                <div class="card stats-card">
                    <div class="card-body text-center">
                        <i class="fas fa-microchip fa-2x mb-2"></i>
                        <h5 id="cpu-usage">0%</h5>
                        <p class="mb-0">CPU Usage</p>
                    </div>
                </div>
            </div>
            <div class="col-md-3">
                <div class="card stats-card">
                    <div class="card-body text-center">
                        <i class="fas fa-memory fa-2x mb-2"></i>
                        <h5 id="ram-usage">0%</h5>
                        <p class="mb-0">RAM Usage</p>
                    </div>
                </div>
            </div>
            <div class="col-md-3">
                <div class="card stats-card">
                    <div class="card-body text-center">
                        <i class="fas fa-play-circle fa-2x mb-2"></i>
                        <h5>{{ running_servers }}</h5>
                        <p class="mb-0">Running Servers</p>
                    </div>
                </div>
            </div>
            <div class="col-md-3">
                <div class="card stats-card">
                    <div class="card-body text-center">
                        <i class="fas fa-stop-circle fa-2x mb-2"></i>
                        <h5>{{ total_servers }}</h5>
                        <p class="mb-0">Total Servers</p>
                    </div>
                </div>
            </div>
        </div>

        <div class="row mt-4">
            <div class="col-12">
                <div class="card">
                    <div style="flex-wrap: wrap; gap: 12px;" class="card-header d-flex justify-content-between align-items-center">
                        <h4 class="mb-0"><i class="fas fa-list me-2"></i>Your Servers</h4>
                        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px; width: 100%;">
                            <a href="/vip" class="btn btn-warning" style="grid-column: 1 / -1;">
                                <i class="fas fa-crown me-1"></i>VIP Plans
                            </a>
                            <a href="/create-universal" class="btn btn-success">
                                <i class="fas fa-bolt me-1"></i>All Script Run
                            </a>
                            <a href="/create" class="btn btn-gradient">
                                <i class="fas fa-plus me-1"></i>Python New Server
                            </a>
                        </div>
                    </div>
                    <div class="card-body">
                        {% if servers %}
                            <div class="row">
                                {% for server_id, server in servers.items() %}
                                    {% set is_expired = server_manager.is_server_expired(server_id) %}
                                    <div class="col-md-6 col-lg-4">
                                        <div class="card server-card 
                                            {% if server.status == 'running' %}status-running
                                            {% elif is_expired %}status-expired
                                            {% else %}status-stopped{% endif %}">
                                            <div class="card-body">
                                                <div class="d-flex justify-content-between align-items-start">
                                                    <h5 class="card-title">
                                                        <i class="fas fa-server me-2"></i>{{ server.name }}
                                                        {% if is_expired %}
                                                            <i class="fas fa-exclamation-triangle text-warning ms-1" title="Expired"></i>
                                                        {% endif %}
                                                    </h5>
                                                    <div class="dropdown">
                                                        <span class="three-dots" data-bs-toggle="dropdown">
                                                            <i class="fas fa-ellipsis-v"></i>
                                                        </span>
                                                        <ul class="dropdown-menu">
                                                            <li><a class="dropdown-item" href="/server/{{ server.id }}"><i class="fas fa-cog me-2"></i>Manage</a></li>
                                                            <li><a class="dropdown-item" href="/server/{{ server.id }}/dependencies"><i class="fas fa-boxes me-2"></i>Dependencies</a></li>
                                                            <li><a class="dropdown-item" href="#" onclick="showServerTerminal('{{ server.id }}')"><i class="fas fa-terminal me-2"></i>Terminal</a></li>
                                                            <li><a class="dropdown-item" href="#" onclick="showFileEditor('{{ server.id }}')"><i class="fas fa-code me-2"></i>File Editor</a></li>
                                                            <li><hr class="dropdown-divider"></li>
                                                            <li><a class="dropdown-item text-danger" href="#" onclick="deleteServer('{{ server.id }}')"><i class="fas fa-trash me-2"></i>Delete</a></li>
                                                        </ul>
                                                    </div>
                                                </div>
                                                <p class="card-text">
                                                    <small class="text-muted">
                                                        <i class="fas fa-calendar me-1"></i>
                                                        Expires: {{ server.expiry_date }}
                                                    </small>
                                                    <br>
                                                    <small class="text-muted">
                                                        <i class="fas fa-network-wired me-1"></i>
                                                        Port: {{ server.port }}
                                                    </small>
                                                    <br>
                                                    <span class="badge 
                                                        {% if server.status == 'running' %}bg-success
                                                        {% elif is_expired %}bg-warning
                                                        {% else %}bg-danger{% endif %}">
                                                        {% if server.status == 'running' %}Running
                                                        {% elif is_expired %}Expired
                                                        {% else %}Stopped{% endif %}
                                                    </span>
                                                </p>
                                                <div class="btn-group w-100">
                                                    <a href="/server/{{ server.id }}" class="btn btn-outline-primary btn-sm">
                                                        <i class="fas fa-cog"></i>
                                                    </a>
                                                    {% if server.status == 'running' %}
                                                        <button onclick="stopServer('{{ server.id }}')" class="btn btn-outline-danger btn-sm">
                                                            <i class="fas fa-stop"></i>
                                                        </button>
                                                        <button onclick="restartServer('{{ server.id }}')" class="btn btn-outline-warning btn-sm">
                                                            <i class="fas fa-redo"></i>
                                                        </button>
                                                    {% else %}
                                                        {% if is_expired %}
                                                            <button onclick="showExpiryModal('{{ server.id }}')" class="btn btn-outline-warning btn-sm">
                                                                <i class="fas fa-calendar-plus"></i>
                                                            </button>
                                                        {% else %}
                                                            <button onclick="startServer('{{ server.id }}')" class="btn btn-outline-success btn-sm">
                                                                <i class="fas fa-play"></i>
                                                            </button>
                                                        {% endif %}
                                                    {% endif %}
                                                </div>
                                            </div>
                                        </div>
                                    </div>
                                {% endfor %}
                            </div>
                        {% else %}
                            <div class="text-center py-5">
                                <i class="fas fa-server fa-4x text-muted mb-3"></i>
                                <h4 class="text-muted">No servers yet</h4>
                                <p class="text-muted">Create your first server to get started</p>
                                <a href="/create-universal" class="btn btn-success me-2">
                                    <i class="fas fa-bolt me-1"></i>All Script Run
                                </a>
                                <a href="/create" class="btn btn-gradient">
                                    <i class="fas fa-plus me-1"></i>Create Your First Server
                                </a>
                            </div>
                        {% endif %}
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- Expiry Modal -->
    <div class="modal fade" id="expiryModal" tabindex="-1">
        <div class="modal-dialog">
            <div class="modal-content">
                <div class="modal-header">
                    <h5 class="modal-title">Update Expiry Date</h5>
                    <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
                </div>
                <div class="modal-body">
                    <p>This server has expired. Please update the expiry date to start it.</p>
                    <div class="mb-3">
                        <label for="modal-expiry-date" class="form-label">New Expiry Date:</label>
                        <input type="date" id="modal-expiry-date" class="form-control">
                    </div>
                </div>
                <div class="modal-footer">
                    <button type="button" class="btn btn-secondary" data-bs-dismiss="modal">Cancel</button>
                    <button type="button" class="btn btn-primary" onclick="updateExpiryFromModal()">Update & Start</button>
                </div>
            </div>
        </div>
    </div>

    <!-- Server Terminal Modal -->
    <div class="modal fade" id="serverTerminalModal" tabindex="-1">
        <div class="modal-dialog modal-xl">
            <div class="modal-content">
                <div class="modal-header">
                    <h5 class="modal-title">Server Terminal - <span id="terminal-server-name"></span></h5>
                    <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
                </div>
                <div class="modal-body">
                    <div class="terminal" id="terminal-output" style="height: 400px;"></div>
                    <div class="input-group mt-3">
                        <input type="text" class="form-control command-input" id="terminal-command" placeholder="Enter command...">
                        <button class="btn btn-gradient" onclick="executeTerminalCommand()">
                            <i class="fas fa-play"></i> Execute
                        </button>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- File Editor Modal -->
    <div class="modal fade" id="fileEditorModal" tabindex="-1">
        <div class="modal-dialog modal-xl">
            <div class="modal-content">
                <div class="modal-header">
                    <h5 class="modal-title">File Editor - <span id="editor-server-name"></span></h5>
                    <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
                </div>
                <div class="modal-body">
                    <div class="row">
                        <div class="col-md-3">
                            <div class="card">
                                <div class="card-header">
                                    <h6 class="mb-0">Files</h6>
                                </div>
                                <div class="card-body file-list" id="modal-file-tree"></div>
                            </div>
                        </div>
                        <div class="col-md-9">
                            <div class="search-replace-panel" id="search-replace-panel" style="display: none;">
                                <div class="row">
                                    <div class="col-md-5">
                                        <label class="form-label">Search:</label>
                                        <input type="text" class="form-control" id="search-text">
                                    </div>
                                    <div class="col-md-5">
                                        <label class="form-label">Replace with:</label>
                                        <input type="text" class="form-control" id="replace-text">
                                    </div>
                                    <div class="col-md-2 d-flex align-items-end">
                                        <div class="btn-group w-100">
                                            <button class="btn btn-sm btn-primary" onclick="replaceAll()">Replace All</button>
                                            <button class="btn btn-sm btn-success" onclick="replaceAndFind()">Replace & Find</button>
                                            <button class="btn btn-sm btn-secondary" onclick="findNext()">Find Next</button>
                                        </div>
                                    </div>
                                </div>
                            </div>
                            <div class="mb-3">
                                <div class="d-flex justify-content-between align-items-center mb-2">
                                    <label class="form-label mb-0">File: <span id="modal-current-file">None</span></label>
                                    <div class="btn-group">
                                        <button class="btn btn-sm btn-outline-primary" onclick="toggleSearchPanel()">
                                            <i class="fas fa-search me-1"></i>Search & Replace
                                        </button>
                                        <button class="btn btn-sm btn-outline-success" onclick="saveModalFile()">
                                            <i class="fas fa-save me-1"></i>Save
                                        </button>
                                    </div>
                                </div>
                                <textarea id="modal-file-content" class="form-control file-editor" placeholder="Select a file to edit"></textarea>
                            </div>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        let currentServerId = null;
        let currentTerminalServerId = null;
        let currentEditorServerId = null;
        let currentSearchIndex = -1;

        // Theme toggle
        const themeToggle = document.getElementById('themeToggle');
        const currentTheme = localStorage.getItem('theme') || 'light';
        
        document.documentElement.setAttribute('data-theme', currentTheme);
        updateThemeIcon(currentTheme);

        themeToggle.addEventListener('click', () => {
            const newTheme = currentTheme === 'light' ? 'dark' : 'light';
            document.documentElement.setAttribute('data-theme', newTheme);
            localStorage.setItem('theme', newTheme);
            updateThemeIcon(newTheme);
        });

        function updateThemeIcon(theme) {
            const icon = themeToggle.querySelector('i');
            icon.className = theme === 'light' ? 'fas fa-moon' : 'fas fa-sun';
        }

        function startServer(serverId) {
            fetch(`/server/${serverId}/start`)
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        location.reload();
                    } else {
                        if (typeof loadLogs === 'function') { loadLogs(); var _lt = document.getElementById('logs-tab'); if (_lt && window.bootstrap) { new bootstrap.Tab(_lt).show(); } }
                        alert('Failed to start server: ' + data.message);
                    }
                });
        }

        function stopServer(serverId) {
            fetch(`/server/${serverId}/stop`)
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        location.reload();
                    }
                });
        }

        function restartServer(serverId) {
            fetch(`/server/${serverId}/restart`)
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        location.reload();
                    } else {
                        alert('Failed to restart server: ' + data.message);
                    }
                });
        }

        function deleteServer(serverId) {
            if (confirm('Are you sure you want to delete this server? This action cannot be undone.')) {
                fetch(`/server/${serverId}/delete`, { method: 'POST' })
                    .then(response => response.json())
                    .then(data => {
                        if (data.success) {
                            location.reload();
                        }
                    });
            }
        }

        function showExpiryModal(serverId) {
            currentServerId = serverId;
            // Set default date to tomorrow
            const tomorrow = new Date();
            tomorrow.setDate(tomorrow.getDate() + 1);
            document.getElementById('modal-expiry-date').value = tomorrow.toISOString().split('T')[0];
            
            const modal = new bootstrap.Modal(document.getElementById('expiryModal'));
            modal.show();
        }

        function updateExpiryFromModal() {
            if (!currentServerId) return;
            
            const newDate = document.getElementById('modal-expiry-date').value;
            const formData = new FormData();
            formData.append('new_date', newDate);

            fetch(`/server/${currentServerId}/update_expiry`, {
                method: 'POST',
                body: formData
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    // Close modal and start server
                    const modal = bootstrap.Modal.getInstance(document.getElementById('expiryModal'));
                    modal.hide();
                    startServer(currentServerId);
                } else {
                    alert('Failed to update expiry date');
                }
            });
        }

        function showServerTerminal(serverId) {
            currentTerminalServerId = serverId;
            const serverName = document.querySelector(`[href="/server/${serverId}"]`).closest('.card').querySelector('.card-title').textContent.trim();
            document.getElementById('terminal-server-name').textContent = serverName;
            
            loadTerminalLogs();
            const modal = new bootstrap.Modal(document.getElementById('serverTerminalModal'));
            modal.show();
        }

        function showFileEditor(serverId) {
            currentEditorServerId = serverId;
            const serverName = document.querySelector(`[href="/server/${serverId}"]`).closest('.card').querySelector('.card-title').textContent.trim();
            document.getElementById('editor-server-name').textContent = serverName;
            
            loadModalFiles();
            const modal = new bootstrap.Modal(document.getElementById('fileEditorModal'));
            modal.show();
        }

        function loadTerminalLogs() {
            if (!currentTerminalServerId) return;
            
            fetch(`/server/${currentTerminalServerId}/logs`)
                .then(response => response.json())
                .then(data => {
                    const terminal = document.getElementById('terminal-output');
                    if (data.logs) {
                        terminal.textContent = data.logs;
                        terminal.scrollTop = terminal.scrollHeight;
                    } else {
                        terminal.textContent = 'No logs available';
                    }
                });
        }

        function executeTerminalCommand() {
            if (!currentTerminalServerId) return;
            
            const command = document.getElementById('terminal-command').value;
            if (!command.trim()) return;

            fetch(`/server/${currentTerminalServerId}/execute`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({ command: command })
            })
            .then(response => response.json())
            .then(data => {
                const terminal = document.getElementById('terminal-output');
                terminal.textContent += `\\n$ ${command}\\n`;
                if (data.success) {
                    terminal.textContent += data.result.stdout || '';
                    if (data.result.stderr) {
                        terminal.textContent += `\\nError: ${data.result.stderr}`;
                    }
                } else {
                    terminal.textContent += `Error: ${data.message}`;
                }
                terminal.scrollTop = terminal.scrollHeight;
                document.getElementById('terminal-command').value = '';
            });
        }

        function loadModalFiles() {
            if (!currentEditorServerId) return;
            
            fetch(`/server/${currentEditorServerId}/files`)
                .then(response => response.json())
                .then(data => {
                    const fileTree = document.getElementById('modal-file-tree');
                    fileTree.innerHTML = '';
                    
                    if (data.files && data.files.length > 0) {
                        data.files.forEach(file => {
                            const fileElement = document.createElement('div');
                            fileElement.className = 'file-item mb-1';
                            const escapedFile = file.replace(/'/g, "\\\\'");
                            fileElement.innerHTML = `
                                <button class="btn btn-sm btn-outline-primary w-100 text-start" onclick="loadModalFile('${escapedFile}')">
                                    <i class="fas fa-file me-1"></i>${file}
                                </button>
                            `;
                            fileTree.appendChild(fileElement);
                        });
                    } else {
                        fileTree.innerHTML = '<p class="text-muted">No files found</p>';
                    }
                });
        }

        function loadModalFile(filePath) {
            if (!currentEditorServerId) return;
            
            fetch(`/server/${currentEditorServerId}/file/${encodeURIComponent(filePath)}`)
                .then(response => response.json())
                .then(data => {
                    document.getElementById('modal-current-file').textContent = filePath;
                    if (data.content) {
                        document.getElementById('modal-file-content').value = data.content;
                    } else {
                        document.getElementById('modal-file-content').value = 'Error loading file content';
                    }
                    currentSearchIndex = -1;
                });
        }

        function saveModalFile() {
            if (!currentEditorServerId) return;
            
            const filePath = document.getElementById('modal-current-file').textContent;
            if (filePath === 'None') return;
            
            const content = document.getElementById('modal-file-content').value;
            const formData = new FormData();
            formData.append('content', content);

            fetch(`/server/${currentEditorServerId}/file/${encodeURIComponent(filePath)}`, {
                method: 'POST',
                body: formData
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    showNotification('File saved successfully!', 'success');
                } else {
                    showNotification('Failed to save file', 'error');
                }
            });
        }

        function toggleSearchPanel() {
            const panel = document.getElementById('search-replace-panel');
            panel.style.display = panel.style.display === 'none' ? 'block' : 'none';
        }

        function findNext() {
            const searchText = document.getElementById('search-text').value;
            if (!searchText) return;
            
            const content = document.getElementById('modal-file-content');
            const text = content.value;
            const index = text.toLowerCase().indexOf(searchText.toLowerCase(), currentSearchIndex + 1);
            
            if (index !== -1) {
                content.focus();
                content.setSelectionRange(index, index + searchText.length);
                currentSearchIndex = index;
            } else {
                showNotification('No more matches found', 'warning');
                currentSearchIndex = -1;
            }
        }

        function replaceAll() {
            const searchText = document.getElementById('search-text').value;
            const replaceText = document.getElementById('replace-text').value;
            if (!searchText) return;
            
            const content = document.getElementById('modal-file-content');
            const newContent = content.value.replace(new RegExp(searchText, 'gi'), replaceText);
            content.value = newContent;
            showNotification('All occurrences replaced', 'success');
        }

        function replaceAndFind() {
            const searchText = document.getElementById('search-text').value;
            const replaceText = document.getElementById('replace-text').value;
            if (!searchText) return;
            
            const content = document.getElementById('modal-file-content');
            const text = content.value;
            
            if (currentSearchIndex !== -1) {
                const before = text.substring(0, currentSearchIndex);
                const after = text.substring(currentSearchIndex + searchText.length);
                content.value = before + replaceText + after;
                content.setSelectionRange(currentSearchIndex, currentSearchIndex + replaceText.length);
            }
            
            findNext();
        }

        function showNotification(message, type) {
            // Create notification element
            const notification = document.createElement('div');
            notification.className = `alert alert-${type === 'success' ? 'success' : type === 'error' ? 'danger' : 'warning'} alert-dismissible fade show`;
            notification.innerHTML = `
                ${message}
                <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
            `;
            
            // Add to page
            document.body.appendChild(notification);
            
            // Auto remove after 3 seconds
            setTimeout(() => {
                if (notification.parentNode) {
                    notification.parentNode.removeChild(notification);
                }
            }, 3000);
        }

        // Update system stats
        function updateStats() {
            fetch('/system_stats')
                .then(response => response.json())
                .then(data => {
                    document.getElementById('cpu-usage').textContent = data.cpu_percent + '%';
                    document.getElementById('ram-usage').textContent = data.ram_usage + '%';
                });
        }

        // Update stats every 5 seconds
        setInterval(updateStats, 5000);
        updateStats();

        // Terminal command input handler
        document.getElementById('terminal-command').addEventListener('keypress', function(e) {
            if (e.key === 'Enter') {
                executeTerminalCommand();
            }
        });
    </script>
</body>
</html>
'''

CREATE_HTML = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Create Server - SR TECH HOSTING</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        :root {
            --bg-color: #f8f9fa;
            --card-bg: #ffffff;
            --text-color: #212529;
            --border-color: #dee2e6;
            --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
        }

        [data-theme="dark"] {
            --bg-color: #121212;
            --card-bg: #1e1e1e;
            --text-color: #e9ecef;
            --border-color: #343a40;
        }

        body {
            background-color: var(--bg-color);
            color: var(--text-color);
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
        }
        .navbar {
            background: var(--primary-gradient);
        }
        .card {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 15px;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
        }
        .btn-gradient {
            background: var(--primary-gradient);
            border: none;
            color: white;
        }
        .btn-gradient:hover {
            background: linear-gradient(135deg, #764ba2 0%, #667eea 100%);
            color: white;
        }
        .theme-toggle {
            background: none;
            border: none;
            color: white;
            font-size: 1.2rem;
            cursor: pointer;
        }
    </style>
</head>
<body>
    <nav class="navbar navbar-expand-lg navbar-dark">
        <div class="container">
            <a class="navbar-brand" href="/">
                <i class="fas fa-server me-2"></i>
                SR TECH HOSTING
            </a>
            <div class="navbar-nav ms-auto">
                <button class="theme-toggle nav-link" id="themeToggle">
                    <i class="fas fa-moon"></i>
                </button>
                <a class="nav-link" href="/">
                    <i class="fas fa-arrow-left me-1"></i>Back to Dashboard
                </a>
            </div>
        </div>
    </nav>

    <div class="container mt-4">
        <div class="row justify-content-center">
            <div class="col-md-8">
                <div class="card">
                    <div class="card-header">
                        <h4 class="mb-0"><i class="fas fa-plus-circle me-2"></i>Create New Server</h4>
                    </div>
                    <div class="card-body">
                        <form method="POST" enctype="multipart/form-data">
                            <div class="mb-3">
                                <label for="name" class="form-label">Server Name</label>
                                <input type="text" class="form-control" id="name" name="name" required 
                                       placeholder="Enter a unique name for your server">
                            </div>
                            
                            <div class="mb-3">
                                <label for="expiry_date" class="form-label">Expiry Date</label>
                                <input type="date" class="form-control" id="expiry_date" name="expiry_date" 
                                       value="{{ default_expiry }}" required>
                                <div class="form-text">
                                    The server will automatically stop when this date is reached.
                                </div>
                            </div>
                            
                            <div class="mb-3">
                                <label for="zip_file" class="form-label">ZIP File</label>
                                <input type="file" class="form-control" id="zip_file" name="zip_file" 
                                       accept=".zip" required>
                                <div class="form-text">
                                    Upload a ZIP file containing your Python application. The main file should be named 
                                    app.py, main.py, server.py, or similar.
                                    <br><strong>Auto-install:</strong> If you include a requirements.txt file, 
                                    dependencies will be automatically installed.
                                </div>
                            </div>
                            
                            <div class="alert alert-info">
                                <h6><i class="fas fa-info-circle me-2"></i>Requirements:</h6>
                                <ul class="mb-0">
                                    <li>ZIP file must contain your Python application</li>
                                    <li>Main file should be named app.py, main.py, etc.</li>
                                    <li>Include requirements.txt for auto dependency installation</li>
                                    <li>Application should run on the specified port</li>
                                    <li>Server will automatically stop when expired</li>
                                </ul>
                            </div>
                            
                            <div class="d-grid gap-2">
                                <button type="submit" class="btn btn-gradient btn-lg">
                                    <i class="fas fa-plus me-2"></i>Create Server
                                </button>
                                <a href="/" class="btn btn-outline-secondary">Cancel</a>
                            </div>
                        </form>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        // Theme toggle
        const themeToggle = document.getElementById('themeToggle');
        const currentTheme = localStorage.getItem('theme') || 'light';
        
        document.documentElement.setAttribute('data-theme', currentTheme);
        updateThemeIcon(currentTheme);

        themeToggle.addEventListener('click', () => {
            const newTheme = currentTheme === 'light' ? 'dark' : 'light';
            document.documentElement.setAttribute('data-theme', newTheme);
            localStorage.setItem('theme', newTheme);
            updateThemeIcon(newTheme);
        });

        function updateThemeIcon(theme) {
            const icon = themeToggle.querySelector('i');
            icon.className = theme === 'light' ? 'fas fa-moon' : 'fas fa-sun';
        }
    </script>
</body>
</html>
'''

SERVER_HTML = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{{ server.name }} - SR TECH HOSTING</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        :root {
            --bg-color: #f8f9fa;
            --card-bg: #ffffff;
            --text-color: #212529;
            --border-color: #dee2e6;
            --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            --secondary-gradient: linear-gradient(135deg, #f093fb 0%, #f5576c 100%);
            --success-gradient: linear-gradient(135deg, #4facfe 0%, #00f2fe 100%);
            --warning-gradient: linear-gradient(135deg, #43e97b 0%, #38f9d7 100%);
            --danger-gradient: linear-gradient(135deg, #fa709a 0%, #fee140 100%);
        }

        [data-theme="dark"] {
            --bg-color: #121212;
            --card-bg: #1e1e1e;
            --text-color: #e9ecef;
            --border-color: #343a40;
        }

        body {
            background-color: var(--bg-color);
            color: var(--text-color);
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            transition: all 0.3s ease;
        }
        .navbar {
            background: var(--primary-gradient);
        }
        .card {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 15px;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
            margin-bottom: 20px;
        }
        .btn-gradient {
            background: var(--primary-gradient);
            border: none;
            color: white;
        }
        .btn-gradient:hover {
            background: var(--secondary-gradient);
            color: white;
        }
        .file-editor {
            height: 400px;
            border: 1px solid var(--border-color);
            border-radius: 5px;
            font-family: 'Courier New', monospace;
            background-color: var(--card-bg);
            color: var(--text-color);
        }
        .file-list {
            max-height: 400px;
            overflow-y: auto;
        }
        .progress {
            height: 10px;
            border-radius: 10px;
        }
        .file-item {
            margin-bottom: 5px;
        }
        .terminal {
            background-color: #1e1e1e;
            color: #00ff00;
            font-family: 'Courier New', monospace;
            padding: 15px;
            border-radius: 5px;
            height: 300px;
            overflow-y: auto;
            white-space: pre-wrap;
            font-size: 12px;
            line-height: 1.4;
        }
        .tab-content {
            border: 1px solid var(--border-color);
            border-top: none;
            border-radius: 0 0 5px 5px;
            padding: 15px;
            background-color: var(--card-bg);
        }
        .nav-tabs .nav-link {
            color: var(--text-color);
        }
        .nav-tabs .nav-link.active {
            background-color: var(--card-bg);
            border-color: var(--border-color) var(--border-color) var(--card-bg);
        }
        .search-replace-panel {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 5px;
            padding: 15px;
            margin-bottom: 15px;
        }
        .command-input {
            background-color: #1e1e1e;
            color: #00ff00;
            border: 1px solid #343a40;
            border-radius: 5px;
            font-family: 'Courier New', monospace;
        }
        .theme-toggle {
            background: none;
            border: none;
            color: white;
            font-size: 1.2rem;
            cursor: pointer;
        }
    </style>
</head>
<body>
    <nav class="navbar navbar-expand-lg navbar-dark">
        <div class="container">
            <a class="navbar-brand" href="/">
                <i class="fas fa-server me-2"></i>
                SR TECH HOSTING
            </a>
            <div class="navbar-nav ms-auto">
                <button class="theme-toggle nav-link" id="themeToggle">
                    <i class="fas fa-moon"></i>
                </button>
                <a class="nav-link" href="/">
                    <i class="fas fa-arrow-left me-1"></i>Back to Dashboard
                </a>
            </div>
        </div>
    </nav>

    <div class="container mt-4">
        <div class="row">
            <div class="col-md-8">
                <div class="card">
                    <div class="card-header d-flex justify-content-between align-items-center">
                        <h4 class="mb-0">
                            <i class="fas fa-server me-2"></i>{{ server.name }}
                            {% if is_expired %}
                                <span class="badge bg-warning ms-2">Expired</span>
                            {% endif %}
                        </h4>
                        <span class="badge 
                            {% if server.status == 'running' %}bg-success
                            {% elif is_expired %}bg-warning
                            {% else %}bg-danger{% endif %}">
                            {% if server.status == 'running' %}Running
                            {% elif is_expired %}Expired
                            {% else %}Stopped{% endif %}
                        </span>
                    </div>
                    <div class="card-body">
                        <div class="row mb-3">
                            <div class="col-md-6">
                                <strong><i class="fas fa-calendar me-2"></i>Expiry Date:</strong>
                                <span id="expiry-display">{{ server.expiry_date }}</span>
                                <button class="btn btn-sm btn-outline-primary ms-2" onclick="showExpiryEditor()">
                                    <i class="fas fa-edit"></i>
                                </button>
                                <div id="expiry-editor" class="input-group mt-2" style="display: none;">
                                    <input type="date" id="new-expiry" class="form-control" value="{{ server.expiry_date }}">
                                    <button class="btn btn-success" onclick="updateExpiry()">
                                        <i class="fas fa-check"></i>
                                    </button>
                                    <button class="btn btn-secondary" onclick="hideExpiryEditor()">
                                        <i class="fas fa-times"></i>
                                    </button>
                                </div>
                            </div>
                            <div class="col-md-6">
                                <strong><i class="fas fa-network-wired me-2"></i>Port:</strong> {{ server.port }}
                            </div>
                        </div>

                        <!-- Dependency Status -->
                        <div class="row mb-3">
                            <div class="col-md-12">
                                {% if server.install_success %}
                                    <div class="alert alert-success">
                                        <i class="fas fa-check-circle me-2"></i>
                                        <strong>Dependencies:</strong> {{ server.install_message }}
                                        <a href="/server/{{ server.id }}/dependencies" class="btn btn-sm btn-outline-success float-end">
                                            <i class="fas fa-boxes me-1"></i>Manage Dependencies
                                        </a>
                                    </div>
                                {% else %}
                                    <div class="alert alert-danger">
                                        <i class="fas fa-exclamation-circle me-2"></i>
                                        <strong>Dependencies Failed:</strong> {{ server.install_message }}
                                        <a href="/server/{{ server.id }}/dependencies" class="btn btn-sm btn-outline-danger float-end">
                                            <i class="fas fa-redo me-1"></i>Fix Dependencies
                                        </a>
                                    </div>
                                {% endif %}
                            </div>
                        </div>

                        <div class="btn-group w-100 mb-4">
                            {% if server.status == 'running' %}
                                <button onclick="stopServer()" class="btn btn-danger">
                                    <i class="fas fa-stop me-2"></i>Stop Server
                                </button>
                                <button onclick="restartServer()" class="btn btn-warning">
                                    <i class="fas fa-redo me-2"></i>Restart Server
                                </button>
                            {% else %}
                                {% if is_expired %}
                                    <button onclick="updateAndStart()" class="btn btn-warning">
                                        <i class="fas fa-calendar-plus me-2"></i>Update Expiry & Start
                                    </button>
                                {% else %}
                                    <button onclick="startServer()" class="btn btn-success">
                                        <i class="fas fa-play me-2"></i>Start Server
                                    </button>
                                {% endif %}
                            {% endif %}
                            <button onclick="deleteServer()" class="btn btn-outline-danger">
                                <i class="fas fa-trash me-2"></i>Delete Server
                            </button>
                        </div>

                        <div class="row">
                            <div class="col-md-6">
                                <div class="card">
                                    <div class="card-header">
                                        <h6 class="mb-0"><i class="fas fa-tachometer-alt me-2"></i>CPU Usage</h6>
                                    </div>
                                    <div class="card-body">
                                        <h3 id="server-cpu">0%</h3>
                                        <div class="progress">
                                            <div id="server-cpu-bar" class="progress-bar" role="progressbar" style="width: 0%"></div>
                                        </div>
                                    </div>
                                </div>
                            </div>
                            <div class="col-md-6">
                                <div class="card">
                                    <div class="card-header">
                                        <h6 class="mb-0"><i class="fas fa-memory me-2"></i>RAM Usage</h6>
                                    </div>
                                    <div class="card-body">
                                        <h3 id="server-ram">0%</h3>
                                        <div class="progress">
                                            <div id="server-ram-bar" class="progress-bar" role="progressbar" style="width: 0%"></div>
                                        </div>
                                    </div>
                                </div>
                            </div>
                        </div>
                    </div>
                </div>

                <!-- Tabs for Terminal and File Editor -->
                <div class="card">
                    <div class="card-header">
                        <ul class="nav nav-tabs card-header-tabs" id="serverTabs" role="tablist">
                            <li class="nav-item" role="presentation">
                                <button class="nav-link active" id="terminal-tab" data-bs-toggle="tab" data-bs-target="#terminal" type="button" role="tab">
                                    <i class="fas fa-terminal me-2"></i>Terminal
                                </button>
                            </li>
                            <li class="nav-item" role="presentation">
                                <button class="nav-link" id="logs-tab" data-bs-toggle="tab" data-bs-target="#logs" type="button" role="tab">
                                    <i class="fas fa-scroll me-2"></i>Logs
                                </button>
                            </li>
                            <li class="nav-item" role="presentation">
                                <button class="nav-link" id="files-tab" data-bs-toggle="tab" data-bs-target="#files" type="button" role="tab">
                                    <i class="fas fa-code me-2"></i>File Editor
                                </button>
                            </li>
                            <li class="nav-item" role="presentation">
                                <button class="nav-link" id="domain-tab" data-bs-toggle="tab" data-bs-target="#domain" type="button" role="tab">
                                    <i class="fas fa-globe me-2"></i>Domain
                                </button>
                            </li>
                            <li class="nav-item" role="presentation">
                                <button class="nav-link" id="env-tab" data-bs-toggle="tab" data-bs-target="#env" type="button" role="tab">
                                    <i class="fas fa-key me-2"></i>Env
                                </button>
                            </li>
                        </ul>
                    </div>
                    <div class="tab-content">
                        <div class="tab-pane fade show active" id="terminal" role="tabpanel">
                            <div class="terminal" id="terminal-output" style="height: 400px;">Terminal ready. Type a command below.</div>
                            <div class="input-group mt-3">
                                <input type="text" class="form-control command-input" id="terminal-command" placeholder="Enter command...">
                                <button class="btn btn-gradient" onclick="executeTerminalCommand()">
                                    <i class="fas fa-play"></i> Execute
                                </button>
                            </div>
                        </div>
                        <div class="tab-pane fade" id="logs" role="tabpanel">
                            <div class="d-flex justify-content-between align-items-center mb-3">
                                <h6 class="mb-0">Server Logs</h6>
                                <button onclick="refreshLogs()" class="btn btn-sm btn-outline-primary">
                                    <i class="fas fa-sync-alt me-1"></i>Refresh
                                </button>
                            </div>
                            <div class="terminal" id="logs-output">
                                Loading logs...
                            </div>
                        </div>
                        <div class="tab-pane fade" id="domain" role="tabpanel">
                            <p>Get a public link for the website this server is running.</p>
                            <button class="btn btn-gradient" id="domain-create" onclick="createDomain()">Create domain</button>
                            <div id="domain-message" class="mt-2"></div>
                            <div id="domain-result" class="mt-3" style="display: none;">
                                <a id="domain-link" target="_blank" rel="noopener" class="d-block mb-2 text-break"></a>
                                <button class="btn btn-sm btn-outline-primary" onclick="copyDomain()">Copy link</button>
                                <button class="btn btn-sm btn-outline-danger" onclick="removeDomain()">Remove domain</button>
                            </div>
                        </div>
                        <div class="tab-pane fade" id="env" role="tabpanel">
                            <div class="mb-3">
                                <label class="form-label" for="env-key">Key</label>
                                <input type="text" id="env-key" class="form-control" placeholder="BOT_TOKEN" autocapitalize="off" autocomplete="off" spellcheck="false">
                            </div>
                            <div class="mb-3">
                                <label class="form-label" for="env-value">Value</label>
                                <input type="text" id="env-value" class="form-control" placeholder="your-token" autocapitalize="off" autocomplete="off" spellcheck="false">
                            </div>
                            <div class="form-check mb-3">
                                <input type="checkbox" class="form-check-input" id="env-secret">
                                <label class="form-check-label" for="env-secret">Secret</label>
                            </div>
                            <div class="d-flex justify-content-end gap-2 mb-3">
                                <button class="btn btn-outline-secondary" onclick="cancelEnv()">Cancel</button>
                                <button class="btn btn-primary" onclick="addEnv()">Add variable</button>
                            </div>
                            <ul class="list-group mb-3" id="env-list"></ul>
                            <label class="form-label" for="env-text">One variable per line, as NAME=value</label>
                            <textarea id="env-text" class="form-control file-editor" style="height: 200px;" placeholder="BOT_TOKEN=your-token" spellcheck="false" disabled></textarea>
                            <button class="btn btn-success mt-2" id="env-save" onclick="saveEnv()" disabled>Save variables</button>
                            <div id="env-message" class="mt-2"></div>
                        </div>
                        <div class="tab-pane fade" id="files" role="tabpanel">
                            <div class="search-replace-panel" id="search-replace-panel" style="display: none;">
                                <div class="row">
                                    <div class="col-md-5">
                                        <label class="form-label">Search:</label>
                                        <input type="text" class="form-control" id="search-text">
                                    </div>
                                    <div class="col-md-5">
                                        <label class="form-label">Replace with:</label>
                                        <input type="text" class="form-control" id="replace-text">
                                    </div>
                                    <div class="col-md-2 d-flex align-items-end">
                                        <div class="btn-group w-100">
                                            <button class="btn btn-sm btn-primary" onclick="replaceAll()">Replace All</button>
                                            <button class="btn btn-sm btn-success" onclick="replaceAndFind()">Replace & Find</button>
                                            <button class="btn btn-sm btn-secondary" onclick="findNext()">Find Next</button>
                                        </div>
                                    </div>
                                </div>
                            </div>
                            <div id="gh">
  <div id="gh-list">
    <div class="d-flex justify-content-end gap-2 mb-2">
      <button class="btn btn-sm btn-success" onclick="newFile()"><i class="fas fa-plus me-1"></i>New file</button>
      <button class="btn btn-sm btn-outline-secondary" onclick="document.getElementById('gh-up').click()"><i class="fas fa-upload me-1"></i>Upload files</button>
      <input type="file" id="gh-up" multiple hidden onchange="uploadFiles(this)">
    </div>
    <div class="list-group" id="file-tree"></div>
  </div>
  <div id="gh-file" hidden>
    <div class="d-flex align-items-center gap-2 mb-2">
      <button class="btn btn-sm btn-outline-secondary" onclick="ghShow('list')"><i class="fas fa-arrow-left me-1"></i>Files</button>
      <strong class="text-break flex-grow-1" id="current-file"></strong>
      <div class="dropdown">
        <button class="btn btn-sm btn-outline-secondary" data-bs-toggle="dropdown" aria-label="File menu"><i class="fas fa-ellipsis-h"></i></button>
        <ul class="dropdown-menu dropdown-menu-end">
          <li><h6 class="dropdown-header">Edit file</h6></li>
          <li><button class="dropdown-item" onclick="editFile()">Edit in place</button></li>
          <li><button class="dropdown-item" onclick="editFile(true)">Rename or move</button></li>
          <li><hr class="dropdown-divider"></li>
          <li><button class="dropdown-item" onclick="copyFile()">Copy</button></li>
          <li><a class="dropdown-item" id="gh-raw" target="_blank">View raw</a></li>
          <li><a class="dropdown-item" id="gh-dl">Download</a></li>
          <li><button class="dropdown-item text-danger" onclick="deleteFile()">Delete file</button></li>
        </ul>
      </div>
    </div>
    <pre id="gh-code" class="border rounded p-2" style="max-height:60vh;overflow:auto"></pre>
  </div>
  <div id="gh-edit" hidden>
    <input class="form-control mb-2" id="gh-name" placeholder="Name your file... (templates/index.html)" autocapitalize="off" autocomplete="off" spellcheck="false">
    <div class="d-flex flex-wrap gap-2 mb-2">
      <button class="btn btn-sm btn-outline-secondary" onclick="cancelEdit()">Cancel changes</button>
      <button class="btn btn-sm btn-success" id="save-btn" onclick="saveFile()">Commit changes</button>
      <button class="btn btn-sm btn-outline-primary" onclick="toggleSearchPanel()">Search &amp; Replace</button>
    </div>
    <textarea id="file-content" class="form-control file-editor" wrap="off" spellcheck="false" autocapitalize="off" placeholder="Enter file contents here" style="min-height:55vh;font-family:monospace"></textarea>
  </div>
  <div class="d-flex gap-2 mt-3">
    <button class="btn btn-sm btn-success" onclick="ghServer('start')">Start</button>
    <button class="btn btn-sm btn-warning" onclick="ghServer('restart')">Restart</button>
  </div>
</div>

                </div>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        let currentServerId = null;
        let currentTerminalServerId = null;
        let currentEditorServerId = null;
        let currentSearchIndex = -1;

        // Theme toggle
        const themeToggle = document.getElementById('themeToggle');
        const currentTheme = localStorage.getItem('theme') || 'light';
        
        document.documentElement.setAttribute('data-theme', currentTheme);
        updateThemeIcon(currentTheme);

        themeToggle.addEventListener('click', () => {
            const newTheme = currentTheme === 'light' ? 'dark' : 'light';
            document.documentElement.setAttribute('data-theme', newTheme);
            localStorage.setItem('theme', newTheme);
            updateThemeIcon(newTheme);
        });

        function updateThemeIcon(theme) {
            const icon = themeToggle.querySelector('i');
            icon.className = theme === 'light' ? 'fas fa-moon' : 'fas fa-sun';
        }

        function startServer(serverId) {
            fetch(`/server/${serverId}/start`)
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        location.reload();
                    } else {
                        if (typeof loadLogs === 'function') { loadLogs(); var _lt = document.getElementById('logs-tab'); if (_lt && window.bootstrap) { new bootstrap.Tab(_lt).show(); } }
                        alert('Failed to start server: ' + data.message);
                    }
                });
        }

        function stopServer(serverId) {
            fetch(`/server/${serverId}/stop`)
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        location.reload();
                    }
                });
        }

        function restartServer(serverId) {
            fetch(`/server/${serverId}/restart`)
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        location.reload();
                    } else {
                        alert('Failed to restart server: ' + data.message);
                    }
                });
        }

        function deleteServer(serverId) {
            if (confirm('Are you sure you want to delete this server? This action cannot be undone.')) {
                fetch(`/server/${serverId}/delete`, { method: 'POST' })
                    .then(response => response.json())
                    .then(data => {
                        if (data.success) {
                            location.reload();
                        }
                    });
            }
        }

        function showExpiryModal(serverId) {
            currentServerId = serverId;
            // Set default date to tomorrow
            const tomorrow = new Date();
            tomorrow.setDate(tomorrow.getDate() + 1);
            document.getElementById('modal-expiry-date').value = tomorrow.toISOString().split('T')[0];
            
            const modal = new bootstrap.Modal(document.getElementById('expiryModal'));
            modal.show();
        }

        function updateExpiryFromModal() {
            if (!currentServerId) return;
            
            const newDate = document.getElementById('modal-expiry-date').value;
            const formData = new FormData();
            formData.append('new_date', newDate);

            fetch(`/server/${currentServerId}/update_expiry`, {
                method: 'POST',
                body: formData
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    // Close modal and start server
                    const modal = bootstrap.Modal.getInstance(document.getElementById('expiryModal'));
                    modal.hide();
                    startServer(currentServerId);
                } else {
                    alert('Failed to update expiry date');
                }
            });
        }

        function showServerTerminal(serverId) {
            currentTerminalServerId = serverId;
            const serverName = document.querySelector(`[href="/server/${serverId}"]`).closest('.card').querySelector('.card-title').textContent.trim();
            document.getElementById('terminal-server-name').textContent = serverName;
            
            loadTerminalLogs();
            const modal = new bootstrap.Modal(document.getElementById('serverTerminalModal'));
            modal.show();
        }

        function showFileEditor(serverId) {
            currentEditorServerId = serverId;
            const serverName = document.querySelector(`[href="/server/${serverId}"]`).closest('.card').querySelector('.card-title').textContent.trim();
            document.getElementById('editor-server-name').textContent = serverName;
            
            loadModalFiles();
            const modal = new bootstrap.Modal(document.getElementById('fileEditorModal'));
            modal.show();
        }

        function loadTerminalLogs() {
            if (!currentTerminalServerId) return;
            
            fetch(`/server/${currentTerminalServerId}/logs`)
                .then(response => response.json())
                .then(data => {
                    const terminal = document.getElementById('terminal-output');
                    if (data.logs) {
                        terminal.textContent = data.logs;
                        terminal.scrollTop = terminal.scrollHeight;
                    } else {
                        terminal.textContent = 'No logs available';
                    }
                });
        }

        function executeTerminalCommand() {
            if (!currentTerminalServerId) return;
            
            const command = document.getElementById('terminal-command').value;
            if (!command.trim()) return;

            fetch(`/server/${currentTerminalServerId}/execute`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({ command: command })
            })
            .then(response => response.json())
            .then(data => {
                const terminal = document.getElementById('terminal-output');
                terminal.textContent += `\\n$ ${command}\\n`;
                if (data.success) {
                    terminal.textContent += data.result.stdout || '';
                    if (data.result.stderr) {
                        terminal.textContent += `\\nError: ${data.result.stderr}`;
                    }
                } else {
                    terminal.textContent += `Error: ${data.message}`;
                }
                terminal.scrollTop = terminal.scrollHeight;
                document.getElementById('terminal-command').value = '';
            });
        }

        function loadModalFiles() {
            if (!currentEditorServerId) return;
            
            fetch(`/server/${currentEditorServerId}/files`)
                .then(response => response.json())
                .then(data => {
                    const fileTree = document.getElementById('modal-file-tree');
                    fileTree.innerHTML = '';
                    
                    if (data.files && data.files.length > 0) {
                        data.files.forEach(file => {
                            const fileElement = document.createElement('div');
                            fileElement.className = 'file-item mb-1';
                            const escapedFile = file.replace(/'/g, "\\\\'");
                            fileElement.innerHTML = `
                                <button class="btn btn-sm btn-outline-primary w-100 text-start" onclick="loadModalFile('${escapedFile}')">
                                    <i class="fas fa-file me-1"></i>${file}
                                </button>
                            `;
                            fileTree.appendChild(fileElement);
                        });
                    } else {
                        fileTree.innerHTML = '<p class="text-muted">No files found</p>';
                    }
                });
        }

        function loadModalFile(filePath) {
            if (!currentEditorServerId) return;
            
            fetch(`/server/${currentEditorServerId}/file/${encodeURIComponent(filePath)}`)
                .then(response => response.json())
                .then(data => {
                    document.getElementById('modal-current-file').textContent = filePath;
                    if (data.content) {
                        document.getElementById('modal-file-content').value = data.content;
                    } else {
                        document.getElementById('modal-file-content').value = 'Error loading file content';
                    }
                    currentSearchIndex = -1;
                });
        }

        function saveModalFile() {
            if (!currentEditorServerId) return;
            
            const filePath = document.getElementById('modal-current-file').textContent;
            if (filePath === 'None') return;
            
            const content = document.getElementById('modal-file-content').value;
            const formData = new FormData();
            formData.append('content', content);

            fetch(`/server/${currentEditorServerId}/file/${encodeURIComponent(filePath)}`, {
                method: 'POST',
                body: formData
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    showNotification('File saved successfully!', 'success');
                } else {
                    showNotification('Failed to save file', 'error');
                }
            });
        }

        function toggleSearchPanel() {
            const panel = document.getElementById('search-replace-panel');
            panel.style.display = panel.style.display === 'none' ? 'block' : 'none';
        }

        function findNext() {
            const searchText = document.getElementById('search-text').value;
            if (!searchText) return;
            
            const content = document.getElementById('modal-file-content');
            const text = content.value;
            const index = text.toLowerCase().indexOf(searchText.toLowerCase(), currentSearchIndex + 1);
            
            if (index !== -1) {
                content.focus();
                content.setSelectionRange(index, index + searchText.length);
                currentSearchIndex = index;
            } else {
                showNotification('No more matches found', 'warning');
                currentSearchIndex = -1;
            }
        }

        function replaceAll() {
            const searchText = document.getElementById('search-text').value;
            const replaceText = document.getElementById('replace-text').value;
            if (!searchText) return;
            
            const content = document.getElementById('modal-file-content');
            const newContent = content.value.replace(new RegExp(searchText, 'gi'), replaceText);
            content.value = newContent;
            showNotification('All occurrences replaced', 'success');
        }

        function replaceAndFind() {
            const searchText = document.getElementById('search-text').value;
            const replaceText = document.getElementById('replace-text').value;
            if (!searchText) return;
            
            const content = document.getElementById('modal-file-content');
            const text = content.value;
            
            if (currentSearchIndex !== -1) {
                const before = text.substring(0, currentSearchIndex);
                const after = text.substring(currentSearchIndex + searchText.length);
                content.value = before + replaceText + after;
                content.setSelectionRange(currentSearchIndex, currentSearchIndex + replaceText.length);
            }
            
            findNext();
        }

        function showNotification(message, type) {
            // Create notification element
            const notification = document.createElement('div');
            notification.className = `alert alert-${type === 'success' ? 'success' : type === 'error' ? 'danger' : 'warning'} alert-dismissible fade show`;
            notification.innerHTML = `
                ${message}
                <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
            `;
            
            // Add to page
            document.body.appendChild(notification);
            
            // Auto remove after 3 seconds
            setTimeout(() => {
                if (notification.parentNode) {
                    notification.parentNode.removeChild(notification);
                }
            }, 3000);
        }

        // Update system stats
        function updateStats() {
            fetch('/system_stats')
                .then(response => response.json())
                .then(data => {
                    document.getElementById('cpu-usage').textContent = data.cpu_percent + '%';
                    document.getElementById('ram-usage').textContent = data.ram_usage + '%';
                });
        }

        // Update stats every 5 seconds
        setInterval(updateStats, 5000);
        updateStats();

        // Terminal command input handler
        document.getElementById('terminal-command').addEventListener('keypress', function(e) {
            if (e.key === 'Enter') {
                executeTerminalCommand();
            }
        });
    </script>
</body>
</html>
'''

CREATE_HTML = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Create Server - SR TECH HOSTING</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        :root {
            --bg-color: #f8f9fa;
            --card-bg: #ffffff;
            --text-color: #212529;
            --border-color: #dee2e6;
            --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
        }

        [data-theme="dark"] {
            --bg-color: #121212;
            --card-bg: #1e1e1e;
            --text-color: #e9ecef;
            --border-color: #343a40;
        }

        body {
            background-color: var(--bg-color);
            color: var(--text-color);
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
        }
        .navbar {
            background: var(--primary-gradient);
        }
        .card {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 15px;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
        }
        .btn-gradient {
            background: var(--primary-gradient);
            border: none;
            color: white;
        }
        .btn-gradient:hover {
            background: linear-gradient(135deg, #764ba2 0%, #667eea 100%);
            color: white;
        }
        .theme-toggle {
            background: none;
            border: none;
            color: white;
            font-size: 1.2rem;
            cursor: pointer;
        }
    </style>
</head>
<body>
    <nav class="navbar navbar-expand-lg navbar-dark">
        <div class="container">
            <a class="navbar-brand" href="/">
                <i class="fas fa-server me-2"></i>
                SR TECH HOSTING
            </a>
            <div class="navbar-nav ms-auto">
                <button class="theme-toggle nav-link" id="themeToggle">
                    <i class="fas fa-moon"></i>
                </button>
                <a class="nav-link" href="/">
                    <i class="fas fa-arrow-left me-1"></i>Back to Dashboard
                </a>
            </div>
        </div>
    </nav>

    <div class="container mt-4">
        <div class="row justify-content-center">
            <div class="col-md-8">
                <div class="card">
                    <div class="card-header">
                        <h4 class="mb-0"><i class="fas fa-plus-circle me-2"></i>Create New Server</h4>
                    </div>
                    <div class="card-body">
                        <form method="POST" enctype="multipart/form-data">
                            <div class="mb-3">
                                <label for="name" class="form-label">Server Name</label>
                                <input type="text" class="form-control" id="name" name="name" required 
                                       placeholder="Enter a unique name for your server">
                            </div>
                            
                            <div class="mb-3">
                                <label for="expiry_date" class="form-label">Expiry Date</label>
                                <input type="date" class="form-control" id="expiry_date" name="expiry_date" 
                                       value="{{ default_expiry }}" required>
                                <div class="form-text">
                                    The server will automatically stop when this date is reached.
                                </div>
                            </div>
                            
                            <div class="mb-3">
                                <label for="zip_file" class="form-label">ZIP File</label>
                                <input type="file" class="form-control" id="zip_file" name="zip_file" 
                                       accept=".zip" required>
                                <div class="form-text">
                                    Upload a ZIP file containing your Python application. The main file should be named 
                                    app.py, main.py, server.py, or similar.
                                    <br><strong>Auto-install:</strong> If you include a requirements.txt file, 
                                    dependencies will be automatically installed.
                                </div>
                            </div>
                            
                            <div class="alert alert-info">
                                <h6><i class="fas fa-info-circle me-2"></i>Requirements:</h6>
                                <ul class="mb-0">
                                    <li>ZIP file must contain your Python application</li>
                                    <li>Main file should be named app.py, main.py, etc.</li>
                                    <li>Include requirements.txt for auto dependency installation</li>
                                    <li>Application should run on the specified port</li>
                                    <li>Server will automatically stop when expired</li>
                                </ul>
                            </div>
                            
                            <div class="d-grid gap-2">
                                <button type="submit" class="btn btn-gradient btn-lg">
                                    <i class="fas fa-plus me-2"></i>Create Server
                                </button>
                                <a href="/" class="btn btn-outline-secondary">Cancel</a>
                            </div>
                        </form>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        // Theme toggle
        const themeToggle = document.getElementById('themeToggle');
        const currentTheme = localStorage.getItem('theme') || 'light';
        
        document.documentElement.setAttribute('data-theme', currentTheme);
        updateThemeIcon(currentTheme);

        themeToggle.addEventListener('click', () => {
            const newTheme = currentTheme === 'light' ? 'dark' : 'light';
            document.documentElement.setAttribute('data-theme', newTheme);
            localStorage.setItem('theme', newTheme);
            updateThemeIcon(newTheme);
        });

        function updateThemeIcon(theme) {
            const icon = themeToggle.querySelector('i');
            icon.className = theme === 'light' ? 'fas fa-moon' : 'fas fa-sun';
        }
    </script>
</body>
</html>
'''

SERVER_HTML = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{{ server.name }} - SR TECH HOSTING</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        :root {
            --bg-color: #f8f9fa;
            --card-bg: #ffffff;
            --text-color: #212529;
            --border-color: #dee2e6;
            --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            --secondary-gradient: linear-gradient(135deg, #f093fb 0%, #f5576c 100%);
            --success-gradient: linear-gradient(135deg, #4facfe 0%, #00f2fe 100%);
            --warning-gradient: linear-gradient(135deg, #43e97b 0%, #38f9d7 100%);
            --danger-gradient: linear-gradient(135deg, #fa709a 0%, #fee140 100%);
        }

        [data-theme="dark"] {
            --bg-color: #121212;
            --card-bg: #1e1e1e;
            --text-color: #e9ecef;
            --border-color: #343a40;
        }

        body {
            background-color: var(--bg-color);
            color: var(--text-color);
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            transition: all 0.3s ease;
        }
        .navbar {
            background: var(--primary-gradient);
        }
        .card {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 15px;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
            margin-bottom: 20px;
        }
        .btn-gradient {
            background: var(--primary-gradient);
            border: none;
            color: white;
        }
        .btn-gradient:hover {
            background: var(--secondary-gradient);
            color: white;
        }
        .file-editor {
            height: 400px;
            border: 1px solid var(--border-color);
            border-radius: 5px;
            font-family: 'Courier New', monospace;
            background-color: var(--card-bg);
            color: var(--text-color);
        }
        .file-list {
            max-height: 400px;
            overflow-y: auto;
        }
        .progress {
            height: 10px;
            border-radius: 10px;
        }
        .file-item {
            margin-bottom: 5px;
        }
        .terminal {
            background-color: #1e1e1e;
            color: #00ff00;
            font-family: 'Courier New', monospace;
            padding: 15px;
            border-radius: 5px;
            height: 300px;
            overflow-y: auto;
            white-space: pre-wrap;
            font-size: 12px;
            line-height: 1.4;
        }
        .tab-content {
            border: 1px solid var(--border-color);
            border-top: none;
            border-radius: 0 0 5px 5px;
            padding: 15px;
            background-color: var(--card-bg);
        }
        .nav-tabs .nav-link {
            color: var(--text-color);
        }
        .nav-tabs .nav-link.active {
            background-color: var(--card-bg);
            border-color: var(--border-color) var(--border-color) var(--card-bg);
        }
        .search-replace-panel {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 5px;
            padding: 15px;
            margin-bottom: 15px;
        }
        .command-input {
            background-color: #1e1e1e;
            color: #00ff00;
            border: 1px solid #343a40;
            border-radius: 5px;
            font-family: 'Courier New', monospace;
        }
        .theme-toggle {
            background: none;
            border: none;
            color: white;
            font-size: 1.2rem;
            cursor: pointer;
        }
    </style>
</head>
<body>
    <nav class="navbar navbar-expand-lg navbar-dark">
        <div class="container">
            <a class="navbar-brand" href="/">
                <i class="fas fa-server me-2"></i>
                SR TECH HOSTING
            </a>
            <div class="navbar-nav ms-auto">
                <button class="theme-toggle nav-link" id="themeToggle">
                    <i class="fas fa-moon"></i>
                </button>
                <a class="nav-link" href="/">
                    <i class="fas fa-arrow-left me-1"></i>Back to Dashboard
                </a>
            </div>
        </div>
    </nav>

    <div class="container mt-4">
        <div class="row">
            <div class="col-md-8">
                <div class="card">
                    <div class="card-header d-flex justify-content-between align-items-center">
                        <h4 class="mb-0">
                            <i class="fas fa-server me-2"></i>{{ server.name }}
                            {% if is_expired %}
                                <span class="badge bg-warning ms-2">Expired</span>
                            {% endif %}
                        </h4>
                        <span class="badge 
                            {% if server.status == 'running' %}bg-success
                            {% elif is_expired %}bg-warning
                            {% else %}bg-danger{% endif %}">
                            {% if server.status == 'running' %}Running
                            {% elif is_expired %}Expired
                            {% else %}Stopped{% endif %}
                        </span>
                    </div>
                    <div class="card-body">
                        <div class="row mb-3">
                            <div class="col-md-6">
                                <strong><i class="fas fa-calendar me-2"></i>Expiry Date:</strong>
                                <span id="expiry-display">{{ server.expiry_date }}</span>
                                <button class="btn btn-sm btn-outline-primary ms-2" onclick="showExpiryEditor()">
                                    <i class="fas fa-edit"></i>
                                </button>
                                <div id="expiry-editor" class="input-group mt-2" style="display: none;">
                                    <input type="date" id="new-expiry" class="form-control" value="{{ server.expiry_date }}">
                                    <button class="btn btn-success" onclick="updateExpiry()">
                                        <i class="fas fa-check"></i>
                                    </button>
                                    <button class="btn btn-secondary" onclick="hideExpiryEditor()">
                                        <i class="fas fa-times"></i>
                                    </button>
                                </div>
                            </div>
                            <div class="col-md-6">
                                <strong><i class="fas fa-network-wired me-2"></i>Port:</strong> {{ server.port }}
                            </div>
                        </div>

                        <!-- Dependency Status -->
                        <div class="row mb-3">
                            <div class="col-md-12">
                                {% if server.install_success %}
                                    <div class="alert alert-success">
                                        <i class="fas fa-check-circle me-2"></i>
                                        <strong>Dependencies:</strong> {{ server.install_message }}
                                        <a href="/server/{{ server.id }}/dependencies" class="btn btn-sm btn-outline-success float-end">
                                            <i class="fas fa-boxes me-1"></i>Manage Dependencies
                                        </a>
                                    </div>
                                {% else %}
                                    <div class="alert alert-danger">
                                        <i class="fas fa-exclamation-circle me-2"></i>
                                        <strong>Dependencies Failed:</strong> {{ server.install_message }}
                                        <a href="/server/{{ server.id }}/dependencies" class="btn btn-sm btn-outline-danger float-end">
                                            <i class="fas fa-redo me-1"></i>Fix Dependencies
                                        </a>
                                    </div>
                                {% endif %}
                            </div>
                        </div>

                        <div class="btn-group w-100 mb-4">
                            {% if server.status == 'running' %}
                                <button onclick="stopServer()" class="btn btn-danger">
                                    <i class="fas fa-stop me-2"></i>Stop Server
                                </button>
                                <button onclick="restartServer()" class="btn btn-warning">
                                    <i class="fas fa-redo me-2"></i>Restart Server
                                </button>
                            {% else %}
                                {% if is_expired %}
                                    <button onclick="updateAndStart()" class="btn btn-warning">
                                        <i class="fas fa-calendar-plus me-2"></i>Update Expiry & Start
                                    </button>
                                {% else %}
                                    <button onclick="startServer()" class="btn btn-success">
                                        <i class="fas fa-play me-2"></i>Start Server
                                    </button>
                                {% endif %}
                            {% endif %}
                            <button onclick="deleteServer()" class="btn btn-outline-danger">
                                <i class="fas fa-trash me-2"></i>Delete Server
                            </button>
                        </div>

                        <div class="row">
                            <div class="col-md-6">
                                <div class="card">
                                    <div class="card-header">
                                        <h6 class="mb-0"><i class="fas fa-tachometer-alt me-2"></i>CPU Usage</h6>
                                    </div>
                                    <div class="card-body">
                                        <h3 id="server-cpu">0%</h3>
                                        <div class="progress">
                                            <div id="server-cpu-bar" class="progress-bar" role="progressbar" style="width: 0%"></div>
                                        </div>
                                    </div>
                                </div>
                            </div>
                            <div class="col-md-6">
                                <div class="card">
                                    <div class="card-header">
                                        <h6 class="mb-0"><i class="fas fa-memory me-2"></i>RAM Usage</h6>
                                    </div>
                                    <div class="card-body">
                                        <h3 id="server-ram">0%</h3>
                                        <div class="progress">
                                            <div id="server-ram-bar" class="progress-bar" role="progressbar" style="width: 0%"></div>
                                        </div>
                                    </div>
                                </div>
                            </div>
                        </div>
                    </div>
                </div>

                <!-- Tabs for Terminal and File Editor -->
                <div class="card">
                    <div class="card-header">
                        <ul class="nav nav-tabs card-header-tabs" id="serverTabs" role="tablist">
                            <li class="nav-item" role="presentation">
                                <button class="nav-link active" id="terminal-tab" data-bs-toggle="tab" data-bs-target="#terminal" type="button" role="tab">
                                    <i class="fas fa-terminal me-2"></i>Terminal
                                </button>
                            </li>
                            <li class="nav-item" role="presentation">
                                <button class="nav-link" id="logs-tab" data-bs-toggle="tab" data-bs-target="#logs" type="button" role="tab">
                                    <i class="fas fa-scroll me-2"></i>Logs
                                </button>
                            </li>
                            <li class="nav-item" role="presentation">
                                <button class="nav-link" id="files-tab" data-bs-toggle="tab" data-bs-target="#files" type="button" role="tab">
                                    <i class="fas fa-code me-2"></i>File Editor
                                </button>
                            </li>
                            <li class="nav-item" role="presentation">
                                <button class="nav-link" id="domain-tab" data-bs-toggle="tab" data-bs-target="#domain" type="button" role="tab">
                                    <i class="fas fa-globe me-2"></i>Domain
                                </button>
                            </li>
                            <li class="nav-item" role="presentation">
                                <button class="nav-link" id="env-tab" data-bs-toggle="tab" data-bs-target="#env" type="button" role="tab">
                                    <i class="fas fa-key me-2"></i>Env
                                </button>
                            </li>
                        </ul>
                    </div>
                    <div class="tab-content">
                        <div class="tab-pane fade show active" id="terminal" role="tabpanel">
                            <div class="terminal" id="terminal-output" style="height: 400px;">Terminal ready. Type a command below.</div>
                            <div class="input-group mt-3">
                                <input type="text" class="form-control command-input" id="terminal-command" placeholder="Enter command...">
                                <button class="btn btn-gradient" onclick="executeTerminalCommand()">
                                    <i class="fas fa-play"></i> Execute
                                </button>
                            </div>
                        </div>
                        <div class="tab-pane fade" id="logs" role="tabpanel">
                            <div class="d-flex justify-content-between align-items-center mb-3">
                                <h6 class="mb-0">Server Logs</h6>
                                <button onclick="refreshLogs()" class="btn btn-sm btn-outline-primary">
                                    <i class="fas fa-sync-alt me-1"></i>Refresh
                                </button>
                            </div>
                            <div class="terminal" id="logs-output">
                                Loading logs...
                            </div>
                        </div>
                        <div class="tab-pane fade" id="domain" role="tabpanel">
                            <p>Get a public link for the website this server is running.</p>
                            <button class="btn btn-gradient" id="domain-create" onclick="createDomain()">Create domain</button>
                            <div id="domain-message" class="mt-2"></div>
                            <div id="domain-result" class="mt-3" style="display: none;">
                                <a id="domain-link" target="_blank" rel="noopener" class="d-block mb-2 text-break"></a>
                                <button class="btn btn-sm btn-outline-primary" onclick="copyDomain()">Copy link</button>
                                <button class="btn btn-sm btn-outline-danger" onclick="removeDomain()">Remove domain</button>
                            </div>
                        </div>
                        <div class="tab-pane fade" id="env" role="tabpanel">
                            <div class="mb-3">
                                <label class="form-label" for="env-key">Key</label>
                                <input type="text" id="env-key" class="form-control" placeholder="BOT_TOKEN" autocapitalize="off" autocomplete="off" spellcheck="false">
                            </div>
                            <div class="mb-3">
                                <label class="form-label" for="env-value">Value</label>
                                <input type="text" id="env-value" class="form-control" placeholder="your-token" autocapitalize="off" autocomplete="off" spellcheck="false">
                            </div>
                            <div class="form-check mb-3">
                                <input type="checkbox" class="form-check-input" id="env-secret">
                                <label class="form-check-label" for="env-secret">Secret</label>
                            </div>
                            <div class="d-flex justify-content-end gap-2 mb-3">
                                <button class="btn btn-outline-secondary" onclick="cancelEnv()">Cancel</button>
                                <button class="btn btn-primary" onclick="addEnv()">Add variable</button>
                            </div>
                            <ul class="list-group mb-3" id="env-list"></ul>
                            <label class="form-label" for="env-text">One variable per line, as NAME=value</label>
                            <textarea id="env-text" class="form-control file-editor" style="height: 200px;" placeholder="BOT_TOKEN=your-token" spellcheck="false" disabled></textarea>
                            <button class="btn btn-success mt-2" id="env-save" onclick="saveEnv()" disabled>Save variables</button>
                            <div id="env-message" class="mt-2"></div>
                        </div>
                        <div class="tab-pane fade" id="files" role="tabpanel">
                            <div class="search-replace-panel" id="search-replace-panel" style="display: none;">
                                <div class="row">
                                    <div class="col-md-5">
                                        <label class="form-label">Search:</label>
                                        <input type="text" class="form-control" id="search-text">
                                    </div>
                                    <div class="col-md-5">
                                        <label class="form-label">Replace with:</label>
                                        <input type="text" class="form-control" id="replace-text">
                                    </div>
                                    <div class="col-md-2 d-flex align-items-end">
                                        <div class="btn-group w-100">
                                            <button class="btn btn-sm btn-primary" onclick="replaceAll()">Replace All</button>
                                            <button class="btn btn-sm btn-success" onclick="replaceAndFind()">Replace & Find</button>
                                            <button class="btn btn-sm btn-secondary" onclick="findNext()">Find Next</button>
                                        </div>
                                    </div>
                                </div>
                            </div>
                            <div class="row">
                                <div class="col-md-4">
                                    <div class="file-list card">
                                        <div class="card-header">
                                            <h6 class="mb-0">Files</h6>
                                        </div>
                                        <div class="card-body">
                                            <div id="file-tree"></div>
                                        </div>
                                    </div>
                                </div>
                                <div class="col-md-8">
                                    <div class="mb-3">
                                        <div class="d-flex justify-content-between align-items-center mb-2">
                                            <label class="form-label mb-0">Selected File: <span id="current-file">None</span></label>
                                            <div class="btn-group">
                                                <button class="btn btn-sm btn-outline-primary" onclick="toggleSearchPanel()">
                                                    <i class="fas fa-search me-1"></i>Search & Replace
                                                </button>
                                                <button class="btn btn-sm btn-outline-success" onclick="saveFile()" id="save-btn" disabled>
                                                    <i class="fas fa-save me-1"></i>Save Changes
                                                </button>
                                            </div>
                                        </div>
                                        <textarea id="file-content" class="form-control file-editor" placeholder="Select a file to edit"></textarea>
                                    </div>
                                </div>
                            </div>
                        </div>
                    </div>
                </div>
            </div>

            <div class="col-md-4">
                <div class="card">
                    <div class="card-header">
                        <h5 class="mb-0"><i class="fas fa-info-circle me-2"></i>Server Information</h5>
                    </div>
                    <div class="card-body">
                        <p><strong>ID:</strong> {{ server.id }}</p>
                        <p><strong>Created:</strong> {{ server.created_at[:10] }}</p>
                        <p><strong>Main File:</strong> {{ server.main_file or 'Not found' }}</p>
                        {% if server.type == 'universal' %}
                        <p><strong>Type:</strong> <span class="badge bg-success">ALL SCRIPT RUN</span> {{ server.project_type or 'unknown' }}</p>
                        <p><strong>Run Command:</strong> <code>{{ server.run_cmd or 'not detected' }}</code></p>
                        <p><strong>Port:</strong> {{ server.port }} <small class="text-muted">(passed as PORT env)</small></p>
                        <a href="/server/{{ server.id }}/dependencies" class="btn btn-sm btn-outline-primary me-1">
                            <i class="fas fa-boxes me-1"></i>Packages
                        </a>
                        <a href="/server/{{ server.id }}/install_logs" target="_blank" class="btn btn-sm btn-outline-secondary">
                            <i class="fas fa-scroll me-1"></i>Setup log
                        </a>
                        {% endif %}
                        <p><strong>Path:</strong> {{ server.path }}</p>
                        
                        {% if is_expired %}
                        <div class="alert alert-warning">
                            <i class="fas fa-exclamation-triangle me-2"></i>
                            This server has expired. Update the expiry date to start it.
                        </div>
                        {% elif server.status == 'running' %}
                        <div class="alert alert-success">
                            <i class="fas fa-check-circle me-2"></i>
                            Server is currently running and accessible.
                        </div>
                        {% else %}
                        <div class="alert alert-danger">
                            <i class="fas fa-stop-circle me-2"></i>
                            Server is stopped. Click start to run it.
                        </div>
                        {% endif %}
                        
                        <div class="d-grid gap-2 mt-3">
                            <a href="/server/{{ server.id }}/dependencies" class="btn btn-info">
                                <i class="fas fa-boxes me-2"></i>Manage Dependencies
                            </a>
                            <a href="/server/{{ server.id }}/install_logs" class="btn btn-outline-info" target="_blank">
                                <i class="fas fa-scroll me-2"></i>View Installation Logs
                            </a>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        const serverId = '{{ server.id }}';
        let currentFile = null;
        let currentSearchIndex = -1;

        // Theme toggle
        const themeToggle = document.getElementById('themeToggle');
        const currentTheme = localStorage.getItem('theme') || 'light';
        
        document.documentElement.setAttribute('data-theme', currentTheme);
        updateThemeIcon(currentTheme);

        themeToggle.addEventListener('click', () => {
            const newTheme = currentTheme === 'light' ? 'dark' : 'light';
            document.documentElement.setAttribute('data-theme', newTheme);
            localStorage.setItem('theme', newTheme);
            updateThemeIcon(newTheme);
        });

        function updateThemeIcon(theme) {
            const icon = themeToggle.querySelector('i');
            icon.className = theme === 'light' ? 'fas fa-moon' : 'fas fa-sun';
        }

        function startServer() {
            fetch(`/server/${serverId}/start`)
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        location.reload();
                    } else {
                        if (typeof loadLogs === 'function') { loadLogs(); var _lt = document.getElementById('logs-tab'); if (_lt && window.bootstrap) { new bootstrap.Tab(_lt).show(); } }
                        alert('Failed to start server: ' + data.message);
                    }
                });
        }

        function stopServer() {
            fetch(`/server/${serverId}/stop`)
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        location.reload();
                    }
                });
        }

        function restartServer() {
            fetch(`/server/${serverId}/restart`)
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        location.reload();
                    } else {
                        alert('Failed to restart server: ' + data.message);
                    }
                });
        }

        function deleteServer() {
            if (confirm('Are you sure you want to delete this server? This action cannot be undone.')) {
                fetch(`/server/${serverId}/delete`, { method: 'POST' })
                    .then(response => response.json())
                    .then(data => {
                        if (data.success) {
                            window.location.href = '/';
                        }
                    });
            }
        }

        function updateAndStart() {
            // Set tomorrow as default
            const tomorrow = new Date();
            tomorrow.setDate(tomorrow.getDate() + 1);
            const newDate = tomorrow.toISOString().split('T')[0];
            
            const formData = new FormData();
            formData.append('new_date', newDate);

            fetch(`/server/${serverId}/update_expiry`, {
                method: 'POST',
                body: formData
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    startServer();
                } else {
                    alert('Failed to update expiry date');
                }
            });
        }

        function showExpiryEditor() {
            document.getElementById('expiry-display').style.display = 'none';
            document.getElementById('expiry-editor').style.display = 'flex';
        }

        function hideExpiryEditor() {
            document.getElementById('expiry-display').style.display = 'block';
            document.getElementById('expiry-editor').style.display = 'none';
        }

        function updateExpiry() {
            const newDate = document.getElementById('new-expiry').value;
            const formData = new FormData();
            formData.append('new_date', newDate);

            fetch(`/server/${serverId}/update_expiry`, {
                method: 'POST',
                body: formData
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    document.getElementById('expiry-display').textContent = newDate;
                    hideExpiryEditor();
                    location.reload();
                } else {
                    alert('Failed to update expiry date');
                }
            });
        }

        // Terminal functions
        function executeTerminalCommand() {
            const command = document.getElementById('terminal-command').value;
            if (!command.trim()) return;

            fetch(`/server/${serverId}/execute`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({ command: command })
            })
            .then(response => response.json())
            .then(data => {
                const terminal = document.getElementById('terminal-output');
                terminal.textContent += `\\n$ ${command}\\n`;
                if (data.success) {
                    terminal.textContent += data.result.stdout || '';
                    if (data.result.stderr) {
                        terminal.textContent += `\\nError: ${data.result.stderr}`;
                    }
                } else {
                    terminal.textContent += `Error: ${data.message}`;
                }
                terminal.scrollTop = terminal.scrollHeight;
                document.getElementById('terminal-command').value = '';
            });
        }

        // Load terminal logs
        function loadLogs() {
            fetch(`/server/${serverId}/logs`)
                .then(response => response.json())
                .then(data => {
                    const logsOutput = document.getElementById('logs-output');
                    if (data.logs) {
                        logsOutput.textContent = data.logs;
                        logsOutput.scrollTop = logsOutput.scrollHeight;
                    } else {
                        logsOutput.textContent = 'No logs available';
                    }
                })
                .catch(error => {
                    console.error('Error loading logs:', error);
                    document.getElementById('logs-output').textContent = 'Error loading logs';
                });
        }

        function refreshLogs() {
            {% if server.type == 'universal' %}
            // All Script Run: Refresh clears the old log (when stopped) so a fresh Start shows a clean log
            fetch(`/server/${serverId}/clear_logs`, { method: 'POST' })
                .then(() => loadLogs())
                .catch(() => loadLogs());
            {% else %}
            loadLogs();
            {% endif %}
        }

        // Load files (GitHub-style editor)
        let ghContent = '';
        const ghUrl = (kind, p) => `/server/${serverId}/${kind}/` + p.split('/').map(encodeURIComponent).join('/');
        function ghShow(v) {
            ['list','file','edit'].forEach(n => document.getElementById('gh-' + n).hidden = n !== v);
            if (v !== 'edit') document.getElementById('search-replace-panel').style.display = 'none';
            if (v === 'list') { currentFile = null; loadFiles(); }
        }
        function loadFiles() {
            fetch(`/server/${serverId}/files`).then(r => r.json()).then(data => {
                const tree = document.getElementById('file-tree');
                tree.textContent = (data.files || []).length ? '' : 'No files yet. Tap New file.';
                (data.files || []).sort().forEach(f => {
                    const b = document.createElement('button');
                    b.className = 'list-group-item list-group-item-action text-break';
                    b.innerHTML = '<i class="fas fa-file me-2"></i>';
                    b.append(f);
                    b.onclick = () => loadFile(f);
                    tree.appendChild(b);
                });
            }).catch(() => document.getElementById('file-tree').textContent = 'Could not load files');
        }
        function loadFile(path) {
            fetch(ghUrl('file', path)).then(r => r.json()).then(data => {
                if (typeof data.content !== 'string') throw 0;
                currentFile = path; ghContent = data.content;
                document.getElementById('current-file').textContent = path;
                document.getElementById('gh-code').textContent = ghContent;
                document.getElementById('gh-raw').href = ghUrl('raw', path);
                document.getElementById('gh-dl').href = ghUrl('raw', path) + '?download=1';
                ghShow('file');
            }).catch(() => showNotification('Could not open file', 'error'));
        }
        function openEditor(name, text) {
            document.getElementById('gh-name').value = name;
            document.getElementById('file-content').value = text;
            currentSearchIndex = -1;
            ghShow('edit');
        }
        function newFile() { currentFile = null; openEditor('', ''); document.getElementById('gh-name').focus(); }
        function editFile(rename) {
            if (ghContent.includes('\u0000')) return showNotification('Binary file: upload a new copy instead', 'error');
            openEditor(currentFile, ghContent);
            if (rename) document.getElementById('gh-name').focus();
        }
        function cancelEdit() { ghShow(currentFile ? 'file' : 'list'); }
        function ghPost(fields, files) {
            const fd = new FormData();
            Object.entries(fields).forEach(([k, v]) => fd.append(k, v));
            (files || []).forEach(f => fd.append('files', f));
            return fetch(`/server/${serverId}/fs`, {method: 'POST', body: fd}).then(r => r.json())
                .then(d => { showNotification(d.message, d.success ? 'success' : 'error'); return d; })
                .catch(() => { showNotification('Request failed', 'error'); return {}; });
        }
        function saveFile() {
            const btn = document.getElementById('save-btn');
            const name = document.getElementById('gh-name').value.trim();
            if (!name) return showNotification('Name your file first', 'error');
            btn.disabled = true;
            ghPost({action: 'commit', old: currentFile || '', path: name,
                    content: document.getElementById('file-content').value})
                .then(d => { btn.disabled = false; if (d.success) loadFile(d.path); });
        }
        function deleteFile() {
            if (confirm('Delete ' + currentFile + '?'))
                ghPost({action: 'delete', path: currentFile}).then(d => { if (d.success) ghShow('list'); });
        }
        function uploadFiles(input) {
            if (input.files.length) ghPost({action: 'upload'}, [...input.files]).then(() => { input.value = ''; loadFiles(); });
        }
        function copyFile() {
            navigator.clipboard.writeText(ghContent).then(() => showNotification('Copied', 'success'))
                .catch(() => showNotification('Copy failed', 'error'));
        }
        function ghServer(action) {
            fetch(`/server/${serverId}/${action}`).then(r => r.json())
                .then(d => showNotification(d.message, d.success ? 'success' : 'error'));
        }

        function toggleSearchPanel() {
            const panel = document.getElementById('search-replace-panel');
            panel.style.display = panel.style.display === 'none' ? 'block' : 'none';
        }

        function findNext() {
            const searchText = document.getElementById('search-text').value;
            if (!searchText) return;
            
            const content = document.getElementById('file-content');
            const text = content.value;
            const index = text.toLowerCase().indexOf(searchText.toLowerCase(), currentSearchIndex + 1);
            
            if (index !== -1) {
                content.focus();
                content.setSelectionRange(index, index + searchText.length);
                currentSearchIndex = index;
            } else {
                showNotification('No more matches found', 'warning');
                currentSearchIndex = -1;
            }
        }

        function replaceAll() {
            const searchText = document.getElementById('search-text').value;
            const replaceText = document.getElementById('replace-text').value;
            if (!searchText) return;
            
            const content = document.getElementById('file-content');
            const newContent = content.value.replace(new RegExp(searchText, 'gi'), replaceText);
            content.value = newContent;
            showNotification('All occurrences replaced', 'success');
        }

        function replaceAndFind() {
            const searchText = document.getElementById('search-text').value;
            const replaceText = document.getElementById('replace-text').value;
            if (!searchText) return;
            
            const content = document.getElementById('file-content');
            const text = content.value;
            
            if (currentSearchIndex !== -1) {
                const before = text.substring(0, currentSearchIndex);
                const after = text.substring(currentSearchIndex + searchText.length);
                content.value = before + replaceText + after;
                content.setSelectionRange(currentSearchIndex, currentSearchIndex + replaceText.length);
            }
            
            findNext();
        }

        function showNotification(message, type) {
            // Create notification element
            const notification = document.createElement('div');
            notification.className = `alert alert-${type === 'success' ? 'success' : type === 'error' ? 'danger' : 'warning'} alert-dismissible fade show`;
            notification.innerHTML = `
                ${message}
                <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
            `;
            
            // Add to page
            document.body.appendChild(notification);
            
            // Auto remove after 3 seconds
            setTimeout(() => {
                if (notification.parentNode) {
                    notification.parentNode.removeChild(notification);
                }
            }, 3000);
        }

        // Update server stats
        function updateServerStats() {
            fetch('/system_stats')
                .then(response => response.json())
                .then(data => {
                    if (data.cpu_percent !== undefined) {
                        document.getElementById('server-cpu').textContent = data.cpu_percent + '%';
                        document.getElementById('server-ram').textContent = data.ram_usage + '%';
                        
                        document.getElementById('server-cpu-bar').style.width = data.cpu_percent + '%';
                        document.getElementById('server-ram-bar').style.width = data.ram_usage + '%';
                        
                        // Color coding
                        document.getElementById('server-cpu-bar').className = 
                            `progress-bar ${data.cpu_percent > 80 ? 'bg-danger' : data.cpu_percent > 60 ? 'bg-warning' : 'bg-success'}`;
                        document.getElementById('server-ram-bar').className = 
                            `progress-bar ${data.ram_usage > 80 ? 'bg-danger' : data.ram_usage > 60 ? 'bg-warning' : 'bg-success'}`;
                    }
                })
                .catch(error => {
                    console.error('Error updating stats:', error);
                });
        }

        // Domain
        function showDomain(url) {
            document.getElementById('domain-result').style.display = url ? 'block' : 'none';
            document.getElementById('domain-create').style.display = url ? 'none' : 'inline-block';
            const link = document.getElementById('domain-link');
            link.textContent = url || '';
            link.href = url || '#';
        }

        function domainRequest(method) {
            const message = document.getElementById('domain-message');
            const button = document.getElementById('domain-create');
            if (method === 'POST') {
                button.disabled = true;
                message.textContent = 'Creating domain, this can take a minute...';
            }
            fetch(`/server/${serverId}/domain`, { method: method })
                .then(r => r.json())
                .then(data => {
                    showDomain(data.url);
                    message.textContent = data.message || '';
                })
                .catch(() => { message.textContent = 'Request failed. Try again.'; })
                .finally(() => { button.disabled = false; });
        }

        function createDomain() { domainRequest('POST'); }
        function removeDomain() { domainRequest('DELETE'); }
        function copyDomain() {
            const url = document.getElementById('domain-link').textContent;
            const message = document.getElementById('domain-message');
            const box = document.createElement('textarea');
            box.value = url;
            document.body.appendChild(box);
            box.select();
            message.textContent = document.execCommand('copy') ? 'Link copied.' : 'Long press the link to copy.';
            box.remove();
        }

        // Env variables
        function loadEnv() {
            fetch(`/server/${serverId}/env`)
                .then(r => r.json())
                .then(data => {
                    if (!data.success) return;
                    document.getElementById('env-text').value = data.text;
                    showEnvList(data.items);
                    document.getElementById('env-text').disabled = false;
                    document.getElementById('env-save').disabled = false;
                });
        }

        function showEnvList(items) {
            const list = document.getElementById('env-list');
            list.textContent = '';
            items.forEach(item => {
                const row = document.createElement('li');
                row.className = 'list-group-item d-flex justify-content-between align-items-center gap-2';
                const label = document.createElement('span');
                label.className = 'text-break';
                label.textContent = item.key + ' = ' + item.value;
                const remove = document.createElement('button');
                remove.className = 'btn btn-sm btn-outline-danger';
                remove.textContent = 'Delete';
                remove.onclick = () => sendEnv({ delete: item.key });
                row.append(label, remove);
                list.appendChild(row);
            });
        }

        function sendEnv(body, done) {
            const message = document.getElementById('env-message');
            fetch(`/server/${serverId}/env`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body)
            })
                .then(r => r.json())
                .then(data => {
                    message.textContent = data.message;
                    if (data.success) {
                        loadEnv();
                        if (done) done();
                    }
                })
                .catch(() => { message.textContent = 'Not saved. Try again.'; });
        }

        function cancelEnv() {
            document.getElementById('env-key').value = '';
            document.getElementById('env-value').value = '';
            document.getElementById('env-secret').checked = false;
            document.getElementById('env-value').type = 'text';
        }

        function addEnv() {
            sendEnv({
                key: document.getElementById('env-key').value,
                value: document.getElementById('env-value').value,
                secret: document.getElementById('env-secret').checked
            }, cancelEnv);
        }

        document.getElementById('env-secret').addEventListener('change', event => {
            document.getElementById('env-value').type = event.target.checked ? 'password' : 'text';
        });

        function saveEnv() {
            fetch(`/server/${serverId}/env`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ text: document.getElementById('env-text').value })
            })
                .then(r => r.json())
                .then(data => {
                    document.getElementById('env-message').textContent = data.message;
                    if (data.success) loadEnv();
                })
                .catch(() => { document.getElementById('env-message').textContent = 'Not saved. Try again.'; });
        }

        // Initialize
        domainRequest('GET');
        loadEnv();
        loadLogs();
        loadFiles();
        updateServerStats();
        setInterval(updateServerStats, 3000);
        
        // Auto-refresh logs every 5 seconds if server is running
        {% if server.status == 'running' %}
        setInterval(loadLogs, 5000);
        {% endif %}

        // Terminal command input handler
        document.getElementById('terminal-command').addEventListener('keypress', function(e) {
            if (e.key === 'Enter') {
                executeTerminalCommand();
            }
        });
    </script>
</body>
</html>
'''

VIP_HTML = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>VIP Plans - SR TECH HOSTING</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        :root {
            --bg-color: #f8f9fa;
            --card-bg: #ffffff;
            --text-color: #212529;
            --border-color: #dee2e6;
            --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
        }

        [data-theme="dark"] {
            --bg-color: #121212;
            --card-bg: #1e1e1e;
            --text-color: #e9ecef;
            --border-color: #343a40;
        }

        body {
            background-color: var(--bg-color);
            color: var(--text-color);
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
        }
        .navbar {
            background: var(--primary-gradient);
        }
        .card {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 15px;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
            transition: transform 0.3s ease;
            margin-bottom: 20px;
        }
        .card:hover {
            transform: translateY(-5px);
        }
        .vip-card {
            border: 2px solid transparent;
        }
        .vip-card.basic {
            border-color: #17a2b8;
        }
        .vip-card.pro {
            border-color: #ffc107;
        }
        .vip-card.enterprise {
            border-color: #dc3545;
        }
        .btn-telegram {
            background: #0088cc;
            border: none;
            color: white;
            padding: 12px 20px;
            font-size: 16px;
            font-weight: 600;
        }
        .btn-telegram:hover {
            background: #0077b3;
            color: white;
            transform: translateY(-2px);
        }
        .theme-toggle {
            background: none;
            border: none;
            color: white;
            font-size: 1.2rem;
            cursor: pointer;
        }
        .price {
            font-size: 2.5rem;
            font-weight: bold;
        }
        .feature-list {
            list-style: none;
            padding: 0;
        }
        .feature-list li {
            padding: 8px 0;
            border-bottom: 1px solid var(--border-color);
        }
        .feature-list li:last-child {
            border-bottom: none;
        }
        .feature-list li i {
            width: 20px;
            margin-right: 10px;
        }
        .popular-badge {
            position: absolute;
            top: -10px;
            right: 20px;
            background: #ffc107;
            color: #000;
            padding: 5px 15px;
            border-radius: 15px;
            font-weight: bold;
            font-size: 0.8rem;
        }
        .telegram-button {
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 8px;
        }
        .plan-header {
            background: var(--primary-gradient);
            color: white;
            padding: 15px;
            border-radius: 10px 10px 0 0;
            margin: -20px -20px 20px -20px;
        }
    </style>
</head>
<body>
    <nav class="navbar navbar-expand-lg navbar-dark">
        <div class="container">
            <a class="navbar-brand" href="/">
                <i class="fas fa-server me-2"></i>
                SR TECH HOSTING
            </a>
            <div class="navbar-nav ms-auto">
                <button class="theme-toggle nav-link" id="themeToggle">
                    <i class="fas fa-moon"></i>
                </button>
                <a class="nav-link" href="/">
                    <i class="fas fa-arrow-left me-1"></i>Back to Dashboard
                </a>
            </div>
        </div>
    </nav>

    <div class="container mt-4">
        <div class="row">
            <div class="col-12 text-center mb-4">
                <h1><i class="fas fa-crown me-2"></i>VIP Plans</h1>
                <p class="lead">Upgrade your account for more servers and premium features</p>
            </div>
        </div>

        <!-- Quick Payment Info -->
        <div class="row mb-4">
            <div class="col-12">
                <div class="card">
                    <div class="card-body text-center">
                        <h4><i class="fab fa-telegram me-2 text-primary"></i>Instant VIP Activation</h4>
                        <p class="mb-0">Click "Buy Now" to open Telegram and complete your payment. VIP activated immediately after payment.</p>
                    </div>
                </div>
            </div>
        </div>

        <div class="row">
            {% for plan_id, plan in vip_plans.items() %}
            <div class="col-md-6 col-lg-3 mb-4">
                <div class="card vip-card {{ plan_id }} position-relative h-100">
                    {% if plan_id == 'pro' %}
                    <div class="popular-badge">MOST POPULAR</div>
                    {% endif %}
                    
                    <div class="plan-header text-center">
                        <h4 class="mb-0">{{ plan.name }}</h4>
                    </div>
                    
                    <div class="card-body d-flex flex-column">
                        <div class="text-center mb-3">
                            <div class="price text-primary">
                                {% if plan.price == 0 %}
                                FREE
                                {% else %}
                                ${{ plan.price }}
                                {% endif %}
                            </div>
                            <p class="text-muted mb-0">
                                {% if plan_id != 'free' %}
                                per 30 days
                                {% else %}
                                forever
                                {% endif %}
                            </p>
                        </div>
                        
                        <ul class="feature-list flex-grow-1">
                            {% for feature in plan.features %}
                            <li><i class="fas fa-check text-success"></i> {{ feature }}</li>
                            {% endfor %}
                        </ul>
                        
                        <div class="mt-auto">
                            {% if user.vip_plan == plan_id %}
                            <button class="btn btn-outline-primary w-100" disabled>
                                <i class="fas fa-check me-2"></i>Current Plan
                            </button>
                            {% elif plan_id == 'free' %}
                            <button class="btn btn-outline-secondary w-100" onclick="activatePlan('free')">
                                <i class="fas fa-sync me-2"></i>Downgrade to Free
                            </button>
                            {% else %}
                            <button class="btn btn-telegram w-100 telegram-button" 
                                    onclick="buyWithTelegram('{{ plan_id }}', '{{ plan.name }}', {{ plan.price }})">
                                <i class="fab fa-telegram me-2"></i>
                                Buy Now - ${{ plan.price }}
                            </button>
                            {% endif %}
                        </div>
                    </div>
                </div>
            </div>
            {% endfor %}
        </div>

        <!-- Payment Instructions -->
        <div class="row mt-4">
            <div class="col-12">
                <div class="card">
                    <div class="card-header">
                        <h4 class="mb-0"><i class="fas fa-info-circle me-2"></i>How to Buy VIP</h4>
                    </div>
                    <div class="card-body">
                        <div class="row">
                            <div class="col-md-4">
                                <div class="text-center">
                                    <div class="bg-primary text-white rounded-circle d-inline-flex align-items-center justify-content-center mb-3" style="width: 60px; height: 60px;">
                                        <i class="fas fa-mouse-pointer fa-lg"></i>
                                    </div>
                                    <h5>1. Click Buy Now</h5>
                                    <p>Choose your plan and click the Buy Now button</p>
                                </div>
                            </div>
                            <div class="col-md-4">
                                <div class="text-center">
                                    <div class="bg-success text-white rounded-circle d-inline-flex align-items-center justify-content-center mb-3" style="width: 60px; height: 60px;">
                                        <i class="fab fa-telegram fa-lg"></i>
                                    </div>
                                    <h5>2. Open Telegram</h5>
                                    <p>Automatically opens Telegram with pre-filled message</p>
                                </div>
                            </div>
                            <div class="col-md-4">
                                <div class="text-center">
                                    <div class="bg-warning text-white rounded-circle d-inline-flex align-items-center justify-content-center mb-3" style="width: 60px; height: 60px;">
                                        <i class="fas fa-bolt fa-lg"></i>
                                    </div>
                                    <h5>3. Instant Activation</h5>
                                    <p>Send payment and get VIP activated immediately</p>
                                </div>
                            </div>
                        </div>
                    </div>
                </div>
            </div>
        </div>

        <!-- Contact Info -->
        <div class="row mt-4">
            <div class="col-12">
                <div class="card">
                    <div class="card-body text-center">
                        <h5><i class="fas fa-headset me-2"></i>Need Help?</h5>
                        <p>Contact us directly on Telegram for instant support</p>
                        <a href="https://t.me/sellerbuyer69" class="btn btn-telegram" target="_blank">
                            <i class="fab fa-telegram me-2"></i>Message @sellerbuyer69
                        </a>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        // Theme toggle
        const themeToggle = document.getElementById('themeToggle');
        const currentTheme = localStorage.getItem('theme') || 'light';
        
        document.documentElement.setAttribute('data-theme', currentTheme);
        updateThemeIcon(currentTheme);

        themeToggle.addEventListener('click', () => {
            const newTheme = currentTheme === 'light' ? 'dark' : 'light';
            document.documentElement.setAttribute('data-theme', newTheme);
            localStorage.setItem('theme', newTheme);
            updateThemeIcon(newTheme);
        });

        function updateThemeIcon(theme) {
            const icon = themeToggle.querySelector('i');
            icon.className = theme === 'light' ? 'fas fa-moon' : 'fas fa-sun';
        }

        function buyWithTelegram(planId, planName, price) {
            // Create a unique payment ID
            const paymentId = 'PY' + Date.now() + Math.random().toString(36).substr(2, 5);
            
            // Create pre-filled Telegram message
            const username = '{{ user.username }}';
            const message = `🚀 **VIP Plan Purchase Request**\\n\\n` +
                           `📦 Plan: ${planName}\\n` +
                           `💰 Price: $${price}\\n` +
                           `👤 Username: ${username}\\n` +
                           `🆔 Payment ID: ${paymentId}\\n\\n` +
                           `Please send payment details and transaction ID.`;
            
            // Encode message for URL
            const encodedMessage = encodeURIComponent(message);
            
            // Create Telegram URL
            const telegramUrl = `https://t.me/sellerbuyer69?text=${encodedMessage}`;
            
            // Save payment info to local storage (for tracking)
            const paymentInfo = {
                planId: planId,
                planName: planName,
                price: price,
                paymentId: paymentId,
                timestamp: new Date().toISOString(),
                username: username
            };
            localStorage.setItem('lastPayment', JSON.stringify(paymentInfo));
            
            // Open Telegram in new tab
            window.open(telegramUrl, '_blank');
            
            // Show confirmation message
            alert(`🚀 Opening Telegram...\\n\\nPlease send this payment ID to @sellerbuyer69:\\n${paymentId}\\n\\nWe'll activate your VIP immediately after payment!`);
        }

        function activatePlan(planId) {
            if (confirm('Are you sure you want to change to Free plan? You will lose VIP benefits.')) {
                fetch('/activate_vip', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                    },
                    body: JSON.stringify({ plan_id: planId })
                })
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        alert('Plan changed successfully!');
                        window.location.href = '/';
                    } else {
                        alert('Error: ' + data.message);
                    }
                })
                .catch(error => {
                    alert('Error changing plan');
                });
            }
        }

        // Check if user just returned from payment
        window.addEventListener('load', function() {
            const lastPayment = localStorage.getItem('lastPayment');
            if (lastPayment) {
                const payment = JSON.parse(lastPayment);
                const timeDiff = Date.now() - new Date(payment.timestamp).getTime();
                const minutesDiff = timeDiff / (1000 * 60);
                
                // If returned within 10 minutes, show message
                if (minutesDiff < 10) {
                    console.log('User returned from payment attempt:', payment);
                }
            }
        });
    </script>
</body>
</html>
'''

ADMIN_DASHBOARD_HTML = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Admin Dashboard - SR TECH ADMIN PANEL</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        :root {
            --bg-color: #f8f9fa;
            --card-bg: #ffffff;
            --text-color: #212529;
            --border-color: #dee2e6;
            --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
        }

        [data-theme="dark"] {
            --bg-color: #121212;
            --card-bg: #1e1e1e;
            --text-color: #e9ecef;
            --border-color: #343a40;
        }

        body {
            background-color: var(--bg-color);
            color: var(--text-color);
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
        }
        .navbar {
            background: var(--primary-gradient);
        }
        .card {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 15px;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
            margin-bottom: 20px;
        }
        .btn-gradient {
            background: var(--primary-gradient);
            border: none;
            color: white;
        }
        .theme-toggle {
            background: none;
            border: none;
            color: white;
            font-size: 1.2rem;
            cursor: pointer;
        }
        .user-avatar {
            width: 40px;
            height: 40px;
            border-radius: 50%;
            object-fit: cover;
        }
    </style>
</head>
<body>
    <nav class="navbar navbar-expand-lg navbar-dark">
        <div class="container">
            <a class="navbar-brand" href="/">
                <i class="fas fa-server me-2"></i>
                SR TECH HOSTING- Admin
            </a>
            <div class="navbar-nav ms-auto">
                <button class="theme-toggle nav-link" id="themeToggle">
                    <i class="fas fa-moon"></i>
                </button>
                <a class="nav-link" href="/">
                    <i class="fas fa-arrow-left me-1"></i>User Dashboard
                </a>
            </div>
        </div>
    </nav>

    <div class="container mt-4">
        <div class="row">
            <div class="col-12">
                <div class="card">
                    <div class="card-header">
                        <h4 class="mb-0"><i class="fas fa-users me-2"></i>User Management</h4>
                    </div>
                    <div class="card-body">
                        <div class="table-responsive">
                            <table class="table table-striped">
                                <thead>
                                    <tr>
                                        <th>Avatar</th>
                                        <th>Username</th>
                                        <th>Email</th>
                                        <th>VIP Plan</th>
                                        <th>Servers</th>
                                        <th>Status</th>
                                        <th>Actions</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {% for user_id, user in all_users.items() %}
                                    <tr>
                                        <td>
                                            <img src="/profile_pic/{{ user_id }}" class="user-avatar" alt="{{ user.username }}">
                                        </td>
                                        <td>{{ user.username }}{% if user.is_admin %} <span class="badge bg-danger">Admin</span>{% endif %}</td>
                                        <td>{{ user.email or 'N/A' }}</td>
                                        <td>
                                            <span class="badge {% if user.vip_plan == 'enterprise' %}bg-danger{% elif user.vip_plan == 'pro' %}bg-warning{% elif user.vip_plan == 'basic' %}bg-info{% else %}bg-secondary{% endif %}">
                                                {{ user.vip_plan|title }}
                                            </span>
                                        </td>
                                        <td>{{ server_counts[user_id] }}/{{ user.max_servers }}</td>
                                        <td>
                                            {% if user_manager.is_vip_expired(user_id) %}
                                                <span class="badge bg-warning">Expired</span>
                                            {% else %}
                                                <span class="badge bg-success">Active</span>
                                            {% endif %}
                                        </td>
                                        <td>
                                            <div class="btn-group">
                                                <button class="btn btn-sm btn-outline-primary" onclick="editUserVIP('{{ user_id }}')">
                                                    <i class="fas fa-crown"></i> VIP
                                                </button>
                                                <button class="btn btn-sm {% if user.reset_requested %}btn-warning{% else %}btn-outline-secondary{% endif %}" onclick="resetPassword('{{ user_id }}')" title="Reset password">
                                                    <i class="fas fa-key"></i>{% if user.reset_requested %} Requested{% endif %}
                                                </button>
                                                <button class="btn btn-sm btn-outline-success" onclick="showServers('{{ user_id }}')" title="Remove servers">
                                                    <i class="fas fa-server"></i>
                                                </button>
                                                {% if not user.is_admin %}
                                                <button class="btn btn-sm btn-outline-danger" onclick="deleteUser('{{ user_id }}')">
                                                    <i class="fas fa-trash"></i>
                                                </button>
                                                {% endif %}
                                            </div>
                                        </td>
                                    </tr>
                                    {% endfor %}
                                </tbody>
                            </table>
                        </div>
                    </div>
                </div>
            </div>
        </div>

        <div class="row">
            <div class="col-md-6">
                <div class="card">
                    <div class="card-header">
                        <h5 class="mb-0"><i class="fas fa-crown me-2"></i>VIP Plan Management</h5>
                    </div>
                    <div class="card-body">
                        {% for plan_id, plan in vip_plans.items() %}
                        <div class="mb-3 p-3 border rounded">
                            <h6>{{ plan.name }}</h6>
                            <form onsubmit="updateVIPPlan('{{ plan_id }}'); return false;">
                                <div class="row">
                                    <div class="col-md-6">
                                        <label>Max Servers:</label>
                                        <input type="number" class="form-control mb-2" id="max_servers_{{ plan_id }}" value="{{ plan.max_servers }}">
                                    </div>
                                    <div class="col-md-6">
                                        <label>Price ($):</label>
                                        <input type="number" step="0.01" class="form-control mb-2" id="price_{{ plan_id }}" value="{{ plan.price }}">
                                    </div>
                                </div>
                                <button type="submit" class="btn btn-sm btn-success">Update</button>
                            </form>
                        </div>
                        {% endfor %}
                    </div>
                </div>
            </div>
            <div class="col-md-6">
                <div class="card">
                    <div class="card-header">
                        <h5 class="mb-0"><i class="fas fa-chart-bar me-2"></i>System Statistics</h5>
                    </div>
                    <div class="card-body">
                        <p><strong>Total Users:</strong> {{ total_users }}</p>
                        <p><strong>Total Servers:</strong> {{ total_servers }}</p>
                        <p><strong>Running Servers:</strong> {{ running_servers }}</p>
                        <p><strong>Free Users:</strong> {{ free_users }}</p>
                        <p><strong>VIP Users:</strong> {{ vip_users }}</p>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <div class="container mb-4">
        <div class="card">
            <div class="card-header"><h5 class="mb-0"><i class="fas fa-envelope me-2"></i>Email for password reset</h5></div>
            <div class="card-body">
                <label class="form-label" for="mail-email">Admin main email (Gmail)</label>
                <input type="email" class="form-control mb-3" id="mail-email">
                <label class="form-label" for="mail-url">Apps Script URL (needed on Railway Hobby)</label>
                <input type="url" class="form-control mb-3" id="mail-url" placeholder="https://script.google.com/macros/s/.../exec">
                <label class="form-label" for="mail-code">Paste this code in script.google.com</label>
                <textarea class="form-control mb-3" id="mail-code" rows="6" readonly></textarea>
                <label class="form-label" for="mail-pass">Gmail App Password (only if no Script URL)</label>
                <input type="password" class="form-control mb-3" id="mail-pass" autocomplete="new-password">
                <button class="btn btn-success" onclick="saveMail(false)">Save</button>
                <button class="btn btn-outline-primary" onclick="saveMail(true)">Save and send test</button>
                <div class="mt-2" id="mail-message"></div>
            </div>
        </div>
    </div>
    <script>
        fetch('/admin/mail_settings').then(r => r.json()).then(data => {
            document.getElementById('mail-email').value = data.email;
            document.getElementById('mail-url').value = data.script_url;
            if (data.has_password) document.getElementById('mail-pass').placeholder = 'Saved. Leave empty to keep it.';
            document.getElementById('mail-code').value = [
                'function doPost(e) {',
                '  var d = JSON.parse(e.postData.contents);',
                "  if (d.secret !== '" + data.secret + "') return ContentService.createTextOutput('no');",
                '  MailApp.sendEmail(d.to, d.subject, d.body);',
                "  return ContentService.createTextOutput('ok');",
                '}'
            ].join(String.fromCharCode(10));
        });

        function saveMail(test) {
            const message = document.getElementById('mail-message');
            message.textContent = 'Please wait...';
            fetch('/admin/mail_settings', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    email: document.getElementById('mail-email').value,
                    script_url: document.getElementById('mail-url').value,
                    app_password: document.getElementById('mail-pass').value,
                    test: test
                })
            })
            .then(r => r.json())
            .then(data => { message.textContent = data.message; })
            .catch(() => { message.textContent = 'Request failed.'; });
        }
    </script>

    <div class="modal fade" id="serversModal" tabindex="-1">
        <div class="modal-dialog">
            <div class="modal-content">
                <div class="modal-header">
                    <h5 class="modal-title">User servers</h5>
                    <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
                </div>
                <div class="modal-body">
                    <ul class="list-group" id="user-server-list"></ul>
                </div>
            </div>
        </div>
    </div>

    <!-- VIP Edit Modal -->
    <div class="modal fade" id="vipModal" tabindex="-1">
        <div class="modal-dialog">
            <div class="modal-content">
                <div class="modal-header">
                    <h5 class="modal-title">Edit User VIP Plan</h5>
                    <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
                </div>
                <div class="modal-body">
                    <p>User: <strong id="modal-username"></strong></p>
                    <div class="mb-3">
                        <label class="form-label">VIP Plan:</label>
                        <select class="form-select" id="vip-plan-select">
                            {% for plan_id, plan in vip_plans.items() %}
                            <option value="{{ plan_id }}">{{ plan.name }} ({{ plan.max_servers }} servers)</option>
                            {% endfor %}
                        </select>
                    </div>
                    <div class="mb-3">
                        <label class="form-label" for="custom-limit">Server limit (0-100):</label>
                        <input type="number" class="form-control" id="custom-limit" min="0" max="100" placeholder="Empty = use plan limit">
                    </div>
                </div>
                <div class="modal-footer">
                    <button type="button" class="btn btn-secondary" data-bs-dismiss="modal">Cancel</button>
                    <button type="button" class="btn btn-primary" onclick="saveVIPChanges()">Save Changes</button>
                </div>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        let currentEditUserId = null;

        // Theme toggle
        const themeToggle = document.getElementById('themeToggle');
        const currentTheme = localStorage.getItem('theme') || 'light';
        
        document.documentElement.setAttribute('data-theme', currentTheme);
        updateThemeIcon(currentTheme);

        themeToggle.addEventListener('click', () => {
            const newTheme = currentTheme === 'light' ? 'dark' : 'light';
            document.documentElement.setAttribute('data-theme', newTheme);
            localStorage.setItem('theme', newTheme);
            updateThemeIcon(newTheme);
        });

        function updateThemeIcon(theme) {
            const icon = themeToggle.querySelector('i');
            icon.className = theme === 'light' ? 'fas fa-moon' : 'fas fa-sun';
        }

        function resetPassword(userId) {
            if (!confirm('Create a new password for this user?')) return;
            fetch('/admin/reset_password', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ user_id: userId })
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    prompt('Copy this password and send it to the user. It is shown only once.', data.password);
                    location.reload();
                } else {
                    alert('Error: ' + data.message);
                }
            });
        }

        function showServers(userId) {
            const list = document.getElementById('user-server-list');
            list.textContent = 'Loading...';
            bootstrap.Modal.getOrCreateInstance(document.getElementById('serversModal')).show();
            fetch('/admin/user_servers/' + userId)
                .then(r => r.json())
                .then(data => {
                    list.textContent = data.servers.length ? '' : 'This user has no servers.';
                    data.servers.forEach(server => {
                        const row = document.createElement('li');
                        row.className = 'list-group-item d-flex justify-content-between align-items-center gap-2';
                        const name = document.createElement('span');
                        name.className = 'text-break';
                        name.textContent = server.name + ' (' + server.status + ')';
                        const remove = document.createElement('button');
                        remove.className = 'btn btn-sm btn-danger';
                        remove.textContent = 'Remove';
                        remove.onclick = () => removeServer(server.id, server.name, userId);
                        row.append(name, remove);
                        list.appendChild(row);
                    });
                });
        }

        function removeServer(serverId, name, userId) {
            if (!confirm('Delete server ' + name + ' and all its files? This cannot be undone.')) return;
            fetch('/admin/delete_server', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ server_id: serverId })
            })
            .then(r => r.json())
            .then(data => {
                if (!data.success) alert('Could not delete the server');
                showServers(userId);
            });
        }

        function editUserVIP(userId) {
            currentEditUserId = userId;
            const userRow = document.querySelector(`[onclick="editUserVIP('${userId}')"]`).closest('tr');
            const username = userRow.querySelector('td:nth-child(2)').textContent.trim();
            
            document.getElementById('modal-username').textContent = username;
            document.getElementById('custom-limit').value = '';
            
            const modal = new bootstrap.Modal(document.getElementById('vipModal'));
            modal.show();
        }

        function saveVIPChanges() {
            if (!currentEditUserId) return;
            
            const planId = document.getElementById('vip-plan-select').value;
            
            fetch('/admin/set_user_vip', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({
                    user_id: currentEditUserId,
                    plan_id: planId,
                    max_servers: document.getElementById('custom-limit').value
                })
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    alert('VIP plan updated successfully');
                    location.reload();
                } else {
                    alert('Error: ' + data.message);
                }
            });
        }

        function updateVIPPlan(planId) {
            const maxServers = document.getElementById(`max_servers_${planId}`).value;
            const price = document.getElementById(`price_${planId}`).value;
            
            fetch('/admin/update_vip_plan', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                },
                body: JSON.stringify({
                    plan_id: planId,
                    max_servers: parseInt(maxServers),
                    price: parseFloat(price)
                })
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    alert('VIP plan updated successfully');
                    location.reload();
                } else {
                    alert('Error: ' + data.message);
                }
            });
        }

        function deleteUser(userId) {
            if (confirm('Are you sure you want to delete this user? This action cannot be undone.')) {
                fetch('/admin/delete_user', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                    },
                    body: JSON.stringify({ user_id: userId })
                })
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        alert('User deleted successfully');
                        location.reload();
                    } else {
                        alert('Error: ' + data.message);
                    }
                });
            }
        }
    </script>
</body>
</html>
'''

PROFILE_HTML = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Profile Settings - SR TECH HOSTING</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        :root {
            --bg-color: #f8f9fa;
            --card-bg: #ffffff;
            --text-color: #212529;
            --border-color: #dee2e6;
            --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
        }

        [data-theme="dark"] {
            --bg-color: #121212;
            --card-bg: #1e1e1e;
            --text-color: #e9ecef;
            --border-color: #343a40;
        }

        body {
            background-color: var(--bg-color);
            color: var(--text-color);
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
        }
        .navbar {
            background: var(--primary-gradient);
        }
        .card {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 15px;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
            margin-bottom: 20px;
        }
        .btn-gradient {
            background: var(--primary-gradient);
            border: none;
            color: white;
        }
        .theme-toggle {
            background: none;
            border: none;
            color: white;
            font-size: 1.2rem;
            cursor: pointer;
        }
        .profile-avatar {
            width: 150px;
            height: 150px;
            border-radius: 50%;
            object-fit: cover;
            border: 5px solid var(--border-color);
        }
        .avatar-upload {
            position: relative;
            display: inline-block;
        }
        .avatar-upload input {
            position: absolute;
            left: 0;
            top: 0;
            opacity: 0;
            width: 100%;
            height: 100%;
            cursor: pointer;
        }
    </style>
</head>
<body>
    <nav class="navbar navbar-expand-lg navbar-dark">
        <div class="container">
            <a class="navbar-brand" href="/">
                <i class="fas fa-server me-2"></i>
                SR TECH HOSTING 
            </a>
            <div class="navbar-nav ms-auto">
                <button class="theme-toggle nav-link" id="themeToggle">
                    <i class="fas fa-moon"></i>
                </button>
                <a class="nav-link" href="/">
                    <i class="fas fa-arrow-left me-1"></i>Back to Dashboard
                </a>
            </div>
        </div>
    </nav>

    <div class="container mt-4">
        <div class="row">
            <div class="col-md-4">
                <div class="card text-center">
                    <div class="card-body">
                        <div class="avatar-upload mb-3">
                            <img src="/profile_pic/{{ user.id }}" class="profile-avatar" id="avatar-preview" alt="{{ user.username }}">
                            <input type="file" id="avatar-input" accept="image/*">
                        </div>
                        <h4>{{ user.username }}</h4>
                        <p class="text-muted">{{ user.email or 'No email' }}</p>
                        <span class="badge {% if user.vip_plan == 'enterprise' %}bg-danger{% elif user.vip_plan == 'pro' %}bg-warning{% elif user.vip_plan == 'basic' %}bg-info{% else %}bg-secondary{% endif %}">
                            {{ user.vip_plan|title }} Plan
                        </span>
                        <div class="mt-3">
                            <button class="btn btn-sm btn-outline-primary" onclick="document.getElementById('avatar-input').click()">
                                <i class="fas fa-camera me-1"></i>Change Avatar
                            </button>
                        </div>
                    </div>
                </div>
            </div>
            <div class="col-md-8">
                <div class="card">
                    <div class="card-header">
                        <h5 class="mb-0"><i class="fas fa-user-cog me-2"></i>Profile Settings</h5>
                    </div>
                    <div class="card-body">
                        <form id="profile-form">
                            <div class="row">
                                <div class="col-md-6">
                                    <div class="mb-3">
                                        <label class="form-label">Username</label>
                                        <input type="text" class="form-control" name="username" value="{{ user.username }}" required>
                                    </div>
                                </div>
                                <div class="col-md-6">
                                    <div class="mb-3">
                                        <label class="form-label">Email</label>
                                        <input type="email" class="form-control" name="email" value="{{ user.email or '' }}">
                                    </div>
                                </div>
                            </div>
                            
                            <div class="row">
                                <div class="col-md-6">
                                    <div class="mb-3">
                                        <label class="form-label">Theme</label>
                                        <select class="form-select" name="theme">
                                            <option value="light" {% if user.theme == 'light' %}selected{% endif %}>Light</option>
                                            <option value="dark" {% if user.theme == 'dark' %}selected{% endif %}>Dark</option>
                                        </select>
                                    </div>
                                </div>
                                <div class="col-md-6">
                                    <div class="mb-3">
                                        <label class="form-label">Language</label>
                                        <select class="form-select" name="language">
                                            <option value="en" {% if user.language == 'en' %}selected{% endif %}>English</option>
                                            <option value="es" {% if user.language == 'es' %}selected{% endif %}>Spanish</option>
                                            <option value="fr" {% if user.language == 'fr' %}selected{% endif %}>French</option>
                                        </select>
                                    </div>
                                </div>
                            </div>
                            
                            <div class="mb-3">
                                <label class="form-label">Custom CSS</label>
                                <textarea class="form-control" name="custom_css" rows="4" placeholder="Enter custom CSS code">{{ user.custom_css or '' }}</textarea>
                                <div class="form-text">Add your own CSS to customize the appearance</div>
                            </div>
                            
                            <button type="submit" class="btn btn-gradient">
                                <i class="fas fa-save me-2"></i>Save Changes
                            </button>
                        </form>
                    </div>
                </div>
                
                <div class="card mt-4">
                    <div class="card-header">
                        <h5 class="mb-0"><i class="fas fa-key me-2"></i>Change Password</h5>
                    </div>
                    <div class="card-body">
                        <form id="password-form">
                            <div class="mb-3">
                                <label class="form-label">Current Password</label>
                                <input type="password" class="form-control" name="current_password" required>
                            </div>
                            <div class="mb-3">
                                <label class="form-label">New Password</label>
                                <input type="password" class="form-control" name="new_password" required minlength="6">
                            </div>
                            <div class="mb-3">
                                <label class="form-label">Confirm New Password</label>
                                <input type="password" class="form-control" name="confirm_password" required>
                            </div>
                            <button type="submit" class="btn btn-gradient">
                                <i class="fas fa-key me-2"></i>Change Password
                            </button>
                        </form>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        // Theme toggle
        const themeToggle = document.getElementById('themeToggle');
        const currentTheme = localStorage.getItem('theme') || 'light';
        
        document.documentElement.setAttribute('data-theme', currentTheme);
        updateThemeIcon(currentTheme);

        themeToggle.addEventListener('click', () => {
            const newTheme = currentTheme === 'light' ? 'dark' : 'light';
            document.documentElement.setAttribute('data-theme', newTheme);
            localStorage.setItem('theme', newTheme);
            updateThemeIcon(newTheme);
        });

        function updateThemeIcon(theme) {
            const icon = themeToggle.querySelector('i');
            icon.className = theme === 'light' ? 'fas fa-moon' : 'fas fa-sun';
        }

        // Avatar upload
        document.getElementById('avatar-input').addEventListener('change', function(e) {
            const file = e.target.files[0];
            if (file) {
                const formData = new FormData();
                formData.append('avatar', file);
                
                fetch('/upload_avatar', {
                    method: 'POST',
                    body: formData
                })
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        document.getElementById('avatar-preview').src = '/profile_pic/{{ user.id }}?t=' + new Date().getTime();
                        alert('Avatar updated successfully!');
                    } else {
                        alert('Error: ' + data.message);
                    }
                });
            }
        });

        // Profile form
        document.getElementById('profile-form').addEventListener('submit', function(e) {
            e.preventDefault();
            const formData = new FormData(this);
            
            fetch('/update_profile', {
                method: 'POST',
                body: formData
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    alert('Profile updated successfully!');
                    localStorage.setItem('theme', formData.get('theme'));
                    document.documentElement.setAttribute('data-theme', formData.get('theme'));
                    updateThemeIcon(formData.get('theme'));
                } else {
                    alert('Error: ' + data.message);
                }
            });
        });

        // Password form
        document.getElementById('password-form').addEventListener('submit', function(e) {
            e.preventDefault();
            const formData = new FormData(this);
            const newPassword = formData.get('new_password');
            const confirmPassword = formData.get('confirm_password');
            
            if (newPassword !== confirmPassword) {
                alert('New passwords do not match!');
                return;
            }
            
            fetch('/change_password', {
                method: 'POST',
                body: formData
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    alert('Password changed successfully!');
                    this.reset();
                } else {
                    alert('Error: ' + data.message);
                }
            });
        });
    </script>
</body>
</html>
'''

# Routes
@app.route('/')
@login_required
def index():
    user_id = session['user_id']
    user = user_manager.get_user(user_id)
    user_servers = server_manager.get_user_servers(user_id)
    
    running_servers = sum(1 for server in user_servers.values() if server['status'] == 'running')
    total_servers = len(user_servers)
    
    return render_template_string(
        INDEX_HTML, 
        servers=user_servers,
        running_servers=running_servers,
        total_servers=total_servers,
        user=user,
        user_servers_count=total_servers,
        now=datetime.now(),
        datetime=datetime,
        server_manager=server_manager
    )

@app.route('/login', methods=['GET', 'POST'])
def login():
    if 'user_id' in session:
        return redirect(url_for('index'))
    
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        
        success, user_id = user_manager.verify_user(username, password)
        if success:
            session['user_id'] = user_id
            return redirect(url_for('index'))
        else:
            flash('Invalid username or password', 'error')
    
    return render_template_string(LOGIN_HTML)

@app.route('/register', methods=['GET', 'POST'])
def register():
    if 'user_id' in session:
        return redirect(url_for('index'))
    
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        confirm_password = request.form.get('confirm_password')
        email = request.form.get('email')
        
        if password != confirm_password:
            flash('Passwords do not match', 'error')
            return render_template_string(REGISTER_HTML)
        
        success, result = user_manager.create_user(username, password, email)
        if success:
            session['user_id'] = result
            return redirect(url_for('index'))
        else:
            flash(result, 'error')
    
    return render_template_string(REGISTER_HTML)

@app.route('/logout')
def logout():
    session.pop('user_id', None)
    return redirect(url_for('login'))

@app.route('/vip')
@login_required
def vip_plans():
    user_id = session['user_id']
    user = user_manager.get_user(user_id)
    vip_plans = user_manager.vip_manager.get_all_plans()
    return render_template_string(VIP_HTML, vip_plans=vip_plans, user=user)

@app.route('/activate_vip', methods=['POST'])
@login_required
def activate_vip():
    data = request.get_json()
    plan_id = data.get('plan_id')
    
    user_id = session['user_id']
    user = user_manager.get_user(user_id)
    
    if not user:
        return jsonify({'success': False, 'message': 'User not found'})
    
    success, message = user_manager.vip_manager.activate_vip(user, plan_id)
    if success:
        user_manager.save_users()
    
    return jsonify({'success': success, 'message': message})

@app.route('/create', methods=['GET', 'POST'])
@login_required
def create_server():
    user_id = session['user_id']
    
    if not server_manager.can_create_server(user_id):
        user = user_manager.get_user(user_id)
        max_servers = user.get('max_servers', 4) if user else 4
        flash(f"Server limit reached. You can only create {max_servers} servers.", 'error')
        return redirect(url_for('index'))
    
    if request.method == 'POST':
        name = request.form.get('name')
        expiry_date = request.form.get('expiry_date')
        zip_file = request.files.get('zip_file')
        
        if name and expiry_date and zip_file:
            zip_path = os.path.join(UPLOAD_FOLDER, zip_file.filename)
            zip_file.save(zip_path)
            
            server_id, message = server_manager.create_server(name, expiry_date, zip_path, user_id)
            
            if os.path.exists(zip_path):
                os.remove(zip_path)
            
            if server_id:
                return redirect(url_for('server_details', server_id=server_id))
            else:
                flash(message, 'error')
        else:
            flash("Please fill all fields", 'error')
    
    default_expiry = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d')
    return render_template_string(CREATE_HTML, default_expiry=default_expiry)

UNIVERSAL_CREATE_HTML = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>All Script Run - SR TECH HOSTING</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        :root {
            --bg-color: #f8f9fa;
            --card-bg: #ffffff;
            --text-color: #212529;
            --border-color: #dee2e6;
            --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
        }
        [data-theme="dark"] {
            --bg-color: #121212;
            --card-bg: #1e1e1e;
            --text-color: #e9ecef;
            --border-color: #343a40;
        }
        body { background-color: var(--bg-color); color: var(--text-color);
               font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; }
        .navbar { background: var(--primary-gradient); }
        .card { background-color: var(--card-bg); border: 1px solid var(--border-color);
                border-radius: 15px; box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1); }
        .form-control, .form-control:focus { background-color: var(--card-bg); color: var(--text-color);
                border-color: var(--border-color); }
        .btn-gradient { background: var(--primary-gradient); border: none; color: white; }
        .btn-gradient:hover { background: linear-gradient(135deg, #764ba2 0%, #667eea 100%); color: white; }
        .theme-toggle { background: none; border: none; color: white; font-size: 1.2rem; cursor: pointer; }
        .chip { display:inline-block; padding:2px 10px; margin:2px; border-radius:20px; font-size:.8rem;
                background: rgba(102,126,234,.15); border:1px solid rgba(102,126,234,.4); }
    </style>
</head>
<body>
    <nav class="navbar navbar-expand-lg navbar-dark">
        <div class="container">
            <a class="navbar-brand" href="/"><i class="fas fa-server me-2"></i>SR TECH HOSTING</a>
            <div class="navbar-nav ms-auto">
                <button class="theme-toggle nav-link" id="themeToggle"><i class="fas fa-moon"></i></button>
                <a class="nav-link" href="/"><i class="fas fa-arrow-left me-1"></i>Back to Dashboard</a>
            </div>
        </div>
    </nav>

    <div class="container mt-4">
        <div class="row justify-content-center">
            <div class="col-md-8">
                {% with messages = get_flashed_messages(with_categories=true) %}
                    {% for category, message in messages %}
                        <div class="alert alert-{{ 'danger' if category == 'error' else category }}">{{ message }}</div>
                    {% endfor %}
                {% endwith %}
                <div class="card">
                    <div class="card-header">
                        <h4 class="mb-0"><i class="fas fa-bolt me-2"></i>All Script Run</h4>
                    </div>
                    <div class="card-body">
                        <form method="POST" enctype="multipart/form-data">
                            <div class="mb-3">
                                <label for="name" class="form-label">Server Name</label>
                                <input type="text" class="form-control" id="name" name="name" required
                                       placeholder="Enter a name for your server">
                            </div>

                            <div class="mb-3">
                                <label for="expiry_date" class="form-label">Expiry Date</label>
                                <input type="date" class="form-control" id="expiry_date" name="expiry_date"
                                       value="{{ default_expiry }}" required>
                            </div>

                            <div class="mb-3">
                                <label for="zip_file" class="form-label">Script ZIP</label>
                                <input type="file" class="form-control" id="zip_file" name="zip_file"
                                       accept=".zip" required>
                                <div class="form-text">
                                    Upload any script as a ZIP. It is extracted automatically, packages are
                                    installed automatically and it starts running.
                                </div>
                            </div>

                            <div class="mb-3">
                                <label for="custom_cmd" class="form-label">
                                    Custom start command <span class="text-muted">(optional)</span>
                                </label>
                                <input type="text" class="form-control" id="custom_cmd" name="custom_cmd"
                                       placeholder="Leave empty for auto-detect, e.g. python3 -u mybot.py">
                            </div>

                            <div class="alert alert-info">
                                <h6><i class="fas fa-magic me-2"></i>How it works</h6>
                                <ul class="mb-2">
                                    <li>After <b>Create Server</b> a loading screen (1% to 100%) shows the ZIP being extracted</li>
                                    <li><code>requirements.txt</code> and <code>package.json</code> packages are downloaded automatically</li>
                                    <li>Then press <b>Start</b> on the server page</li>
                                    <li>If a package is missing, the <b>Logs</b> tab shows which one. Install it from
                                        <b>Packages</b>, press <b>Refresh</b> in Logs (it clears the old log) and Start again</li>
                                    <li>Your script gets the port in the <code>PORT</code> environment variable</li>
                                </ul>
                                <span class="chip">Python</span><span class="chip">Telegram / Discord bots</span>
                                <span class="chip">Flask / FastAPI / aiohttp sites</span><span class="chip">Node.js</span>
                                <span class="chip">PHP</span><span class="chip">Shell (.sh)</span>
                                <span class="chip">Static HTML</span><span class="chip">Procfile</span>
                            </div>

                            <div class="d-grid gap-2">
                                <button type="submit" class="btn btn-gradient btn-lg">
                                    <i class="fas fa-bolt me-2"></i>Create Server
                                </button>
                                <a href="/" class="btn btn-outline-secondary">Cancel</a>
                            </div>
                        </form>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
    <script>
        const themeToggle = document.getElementById('themeToggle');
        function applyTheme(theme) {
            document.documentElement.setAttribute('data-theme', theme);
            localStorage.setItem('theme', theme);
            themeToggle.querySelector('i').className = theme === 'light' ? 'fas fa-moon' : 'fas fa-sun';
        }
        applyTheme(localStorage.getItem('theme') || 'light');
        themeToggle.addEventListener('click', () => {
            applyTheme(document.documentElement.getAttribute('data-theme') === 'light' ? 'dark' : 'light');
        });
    </script>
</body>
</html>
'''


@app.route('/create-universal', methods=['GET', 'POST'])
@login_required
def create_universal_server():
    user_id = session['user_id']

    if not server_manager.can_create_server(user_id):
        user = user_manager.get_user(user_id)
        max_servers = user.get('max_servers', 4) if user else 4
        flash(f"Server limit reached. You can only create {max_servers} servers.", 'error')
        return redirect(url_for('index'))

    if request.method == 'POST':
        name = (request.form.get('name') or '').strip()
        expiry_date = request.form.get('expiry_date')
        zip_file = request.files.get('zip_file')
        custom_cmd = (request.form.get('custom_cmd') or '').strip()

        if name and expiry_date and zip_file and zip_file.filename:
            tmp_zip = os.path.join(UPLOAD_FOLDER, uuid.uuid4().hex + '.zip')
            zip_file.save(tmp_zip)
            # create() takes over the zip file (extracts it in the background, then deletes it)
            server_id, message = UniversalRunner.create(name, expiry_date, tmp_zip, user_id, custom_cmd)
            if server_id:
                return redirect(url_for('universal_setup', server_id=server_id))
            flash(message, 'error')
        else:
            flash("Please fill all fields", 'error')

    default_expiry = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d')
    return render_template_string(UNIVERSAL_CREATE_HTML, default_expiry=default_expiry)


UNIVERSAL_SETUP_HTML = '''
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Creating {{ server.name }} - SR TECH HOSTING</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
    <style>
        :root { --bg-color:#f8f9fa; --card-bg:#fff; --text-color:#212529; --border-color:#dee2e6;
                --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%); }
        [data-theme="dark"] { --bg-color:#121212; --card-bg:#1e1e1e; --text-color:#e9ecef; --border-color:#343a40; }
        body { background:var(--bg-color); color:var(--text-color); font-family:'Segoe UI',Tahoma,sans-serif; }
        .navbar { background: var(--primary-gradient); }
        .card { background:var(--card-bg); border:1px solid var(--border-color); border-radius:15px;
                box-shadow:0 4px 6px rgba(0,0,0,.1); }
        .progress { height: 28px; border-radius: 14px; }
        .progress-bar { background: var(--primary-gradient); transition: width .6s ease; font-weight:600; }
        .pct { font-size: 3rem; font-weight: 700; }
        .logbox { background:#0d1117; color:#c9d1d9; font-family:'Courier New',monospace; font-size:12px;
                  height:220px; overflow-y:auto; white-space:pre-wrap; border-radius:8px; padding:10px; }
        .btn-gradient { background: var(--primary-gradient); border:none; color:#fff; }
        .btn-gradient:hover { color:#fff; opacity:.9; }
    </style>
</head>
<body>
    <nav class="navbar navbar-dark">
        <div class="container">
            <a class="navbar-brand" href="/"><i class="fas fa-server me-2"></i>SR TECH HOSTING</a>
        </div>
    </nav>
    <div class="container mt-4" style="max-width: 720px;">
        <div class="card">
            <div class="card-body text-center p-4">
                <h4 class="mb-1"><i class="fas fa-bolt me-2"></i>Creating server</h4>
                <p class="text-muted mb-3">{{ server.name }}</p>
                <div id="spinner" class="mb-2"><i class="fas fa-circle-notch fa-spin fa-2x"></i></div>
                <div class="pct" id="pct">1%</div>
                <div class="progress my-3">
                    <div class="progress-bar progress-bar-striped progress-bar-animated" id="bar"
                         role="progressbar" style="width: 1%"></div>
                </div>
                <p id="msg" class="mb-3">Starting...</p>
                <div class="logbox text-start" id="logbox">Loading...</div>
                <div id="result" class="mt-3" style="display:none"></div>
            </div>
        </div>
    </div>
    <script>
        const sid = "{{ server.id }}";
        const bar = document.getElementById('bar'), pct = document.getElementById('pct'),
              msg = document.getElementById('msg'), logbox = document.getElementById('logbox'),
              result = document.getElementById('result');
        document.documentElement.setAttribute('data-theme', localStorage.getItem('theme') || 'light');

        function finish(d) {
            document.getElementById('spinner').style.display = 'none';
            bar.classList.remove('progress-bar-animated');
            result.style.display = 'block';
            if (d.install_success) {
                msg.textContent = 'Setup complete!';
                result.innerHTML = '<div class="alert alert-success mb-2"><i class="fas fa-check-circle me-2"></i>Everything is ready. Press <b>Start</b> on the next page.</div>' +
                    '<a class="btn btn-gradient" href="/server/' + sid + '">Open server</a>';
                setTimeout(function () { location.href = '/server/' + sid; }, 1800);
            } else {
                msg.textContent = 'Setup finished with problems';
                result.innerHTML = '<div class="alert alert-warning mb-2"><i class="fas fa-exclamation-triangle me-2"></i>' +
                    (d.install_message || 'Some packages failed.') + '<br>Check the log above. You can install packages later from <b>Packages</b>.</div>' +
                    '<a class="btn btn-gradient me-2" href="/server/' + sid + '">Open server</a>' +
                    '<a class="btn btn-outline-primary" href="/server/' + sid + '/dependencies">Packages</a>';
            }
        }

        function poll() {
            fetch('/server/' + sid + '/setup_status')
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    if (d.error) { msg.textContent = d.error; return; }
                    bar.style.width = d.progress + '%';
                    pct.textContent = d.progress + '%';
                    msg.textContent = d.message;
                    logbox.textContent = d.log || '...';
                    logbox.scrollTop = logbox.scrollHeight;
                    if (d.phase === 'ready') { finish(d); return; }
                    setTimeout(poll, 1000);
                })
                .catch(function () { setTimeout(poll, 2000); });
        }
        poll();
    </script>
</body>
</html>
'''


def _own_server_or_none(server_id):
    srv = server_manager.servers.get(server_id)
    if not srv or srv.get('user_id') != session.get('user_id'):
        return None
    return srv


@app.route('/server/<server_id>/setup')
@login_required
def universal_setup(server_id):
    srv = _own_server_or_none(server_id)
    if not srv:
        return redirect(url_for('index'))
    return render_template_string(UNIVERSAL_SETUP_HTML, server=srv)


@app.route('/server/<server_id>/setup_status')
@login_required
def universal_setup_status(server_id):
    srv = _own_server_or_none(server_id)
    if not srv:
        return jsonify({'error': 'Server not found'})
    log = ''
    try:
        log = UniversalRunner._tail(srv.get('install_log_path', ''), 4000)
    except Exception:
        pass
    return jsonify({
        'phase': srv.get('phase', 'ready'),
        'progress': srv.get('progress', 100),
        'message': srv.get('progress_msg', ''),
        'install_success': srv.get('install_success', True),
        'install_message': srv.get('install_message', ''),
        'log': log,
    })


@app.route('/server/<server_id>/clear_logs', methods=['POST'])
@login_required
def clear_server_logs(server_id):
    srv = _own_server_or_none(server_id)
    if not srv:
        return jsonify({'success': False, 'message': 'Server not found'})
    info = server_processes.get(server_id)
    if info and info['process'].poll() is None:
        return jsonify({'success': True, 'cleared': False})   # running: keep live log
    try:
        open(os.path.join(srv['log_path'], 'server.log'), 'w').close()
    except Exception:
        pass
    return jsonify({'success': True, 'cleared': True})


@app.route('/server/<server_id>')
@login_required
def server_details(server_id):
    if server_id not in server_manager.servers:
        return redirect(url_for('index'))
    
    server = server_manager.servers[server_id]
    
    if server.get('user_id') != session['user_id']:
        return "Access denied", 403
    
    _s = server_manager.servers[server_id]
    if _s.get('type') == 'universal' and _s.get('phase') == 'installing':
        return redirect(url_for('universal_setup', server_id=server_id))
    
    is_expired = server_manager.is_server_expired(server_id)
    
    return render_template_string(
        SERVER_HTML, 
        server=server, 
        is_expired=is_expired,
        now=datetime.now(),
        datetime=datetime
    )

@app.route('/server/<server_id>/start')
@login_required
def start_server(server_id):
    if server_id not in server_manager.servers:
        return jsonify({'success': False, 'message': 'Server not found'})
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return jsonify({'success': False, 'message': 'Access denied'})
    
    success, message = server_manager.start_server(server_id)
    return jsonify({'success': success, 'message': message})

@app.route('/server/<server_id>/stop')
@login_required
def stop_server(server_id):
    if server_id not in server_manager.servers:
        return jsonify({'success': False, 'message': 'Server not found'})
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return jsonify({'success': False, 'message': 'Access denied'})
    
    DomainManager.stop(server_id)
    success = server_manager.stop_server(server_id)
    return jsonify({'success': success})

@app.route('/server/<server_id>/restart')
@login_required
def restart_server(server_id):
    if server_id not in server_manager.servers:
        return jsonify({'success': False, 'message': 'Server not found'})
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return jsonify({'success': False, 'message': 'Access denied'})
    
    success, message = server_manager.restart_server(server_id)
    return jsonify({'success': success, 'message': message})

@app.route('/server/<server_id>/update_expiry', methods=['POST'])
@login_required
def update_expiry(server_id):
    if server_id not in server_manager.servers:
        return jsonify({'success': False, 'message': 'Server not found'})
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return jsonify({'success': False, 'message': 'Access denied'})
    
    new_date = request.form.get('new_date')
    success = server_manager.update_expiry_date(server_id, new_date)
    return jsonify({'success': success})

@app.route('/server/<server_id>/delete', methods=['POST'])
@login_required
def delete_server(server_id):
    if server_id not in server_manager.servers:
        return jsonify({'success': False, 'message': 'Server not found'})
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return jsonify({'success': False, 'message': 'Access denied'})
    
    success = server_manager.delete_server(server_id)
    return jsonify({'success': success})

@app.route('/server/<server_id>/logs')
@login_required
def server_logs(server_id):
    if server_id not in server_manager.servers:
        return jsonify({'error': 'Server not found'})
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return jsonify({'error': 'Access denied'})
    
    logs = server_manager.get_server_logs(server_id, lines=100)
    return jsonify({'logs': logs})

@app.route('/server/<server_id>/files')
@login_required
def server_files(server_id):
    if server_id not in server_manager.servers:
        return jsonify({'error': 'Server not found'})
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return jsonify({'error': 'Access denied'})
    
    files = server_manager.get_server_files(server_id)
    return jsonify({'files': files})

@app.route('/server/<server_id>/file/<path:file_path>')
@login_required
def get_file(server_id, file_path):
    if server_id not in server_manager.servers:
        return jsonify({'error': 'Server not found'})
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return jsonify({'error': 'Access denied'})
    
    content = server_manager.get_file_content(server_id, file_path)
    if content is not None:
        return jsonify({'content': content})
    else:
        return jsonify({'error': 'File not found'}), 404

@app.route('/server/<server_id>/file/<path:file_path>', methods=['POST'])
@login_required
def save_file(server_id, file_path):
    if server_id not in server_manager.servers:
        return jsonify({'success': False, 'message': 'Server not found'})
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return jsonify({'success': False, 'message': 'Access denied'})
    
    content = request.form.get('content')
    success = server_manager.save_file_content(server_id, file_path, content)
    return jsonify({'success': success})

def _safe_path(root, rel):
    rel = (rel or '').replace('\\', '/').strip().strip('/')
    parts = rel.split('/')
    if not rel or any(p == '' or p.startswith('.') for p in parts):
        return None, None
    full = os.path.realpath(os.path.join(root, *parts))
    return (full, rel) if full.startswith(root + os.sep) else (None, None)

@app.route('/server/<server_id>/raw/<path:file_path>')
@login_required
def raw_file(server_id, file_path):
    srv = server_manager.servers.get(server_id)
    if not srv or srv.get('user_id') != session['user_id']:
        return "Access denied", 403
    full, rel = _safe_path(os.path.realpath(srv['path']), file_path)
    if not full or not os.path.isfile(full):
        return "File not found", 404
    download = bool(request.args.get('download'))
    resp = send_file(full, as_attachment=download, download_name=os.path.basename(full),
                     mimetype=None if download else 'text/plain')
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp

@app.route('/server/<server_id>/fs', methods=['POST'])
@login_required
def file_action(server_id):
    def reply(ok, message, **extra):
        return jsonify(dict(success=ok, message=message, **extra))
    srv = server_manager.servers.get(server_id)
    if not srv or srv.get('user_id') != session['user_id']:
        return reply(False, 'Access denied')
    root = os.path.realpath(srv['path'])
    action = request.form.get('action')
    bad = 'Invalid name (no ".." or names starting with a dot)'
    try:
        if action == 'upload':
            done = 0
            for f in request.files.getlist('files'):
                full, rel = _safe_path(root, os.path.basename(f.filename or ''))
                if full and not os.path.isdir(full):
                    f.save(full)
                    done += 1
            message, path = f'{done} file(s) uploaded', ''
        else:
            full, path = _safe_path(root, request.form.get('path'))
            if not full:
                return reply(False, bad)
            if action == 'delete':
                os.remove(full)
                message = 'File deleted'
            elif action == 'commit':
                old = request.form.get('old', '')
                old_full, old_rel = _safe_path(root, old) if old else (None, None)
                if old and not old_full:
                    return reply(False, bad)
                if old_full != full and os.path.exists(full):
                    return reply(False, 'A file with this name already exists')
                os.makedirs(os.path.dirname(full), exist_ok=True)
                if old_full and old_full != full:
                    os.rename(old_full, full)
                    if srv.get('main_file') == old_rel:
                        srv['main_file'] = path
                        server_manager.save_servers()
                with open(full, 'w', encoding='utf-8', newline='') as fh:
                    fh.write(request.form.get('content', '').replace('\r\n', '\n'))
                message = 'Changes committed'
            else:
                return reply(False, 'Unknown action')
        if not srv.get('main_file') and srv.get('type') != 'universal':
            srv['main_file'] = server_manager.find_main_file(root)
            server_manager.save_servers()
        if srv.get('status') == 'running':
            ok, info = server_manager.restart_server(server_id)
            message += ', server restarted' if ok else f', restart failed: {info}'
        return reply(True, message, path=path)
    except OSError as e:
        return reply(False, f'File error: {e.strerror}')

@app.route('/server/<server_id>/execute', methods=['POST'])
@login_required
def execute_server_command(server_id):
    if server_id not in server_manager.servers:
        return jsonify({'success': False, 'message': 'Server not found'})
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return jsonify({'success': False, 'message': 'Access denied'})
    
    data = request.get_json()
    command = data.get('command')
    
    if not command:
        return jsonify({'success': False, 'message': 'No command provided'})
    
    success, result = server_manager.execute_command(server_id, command)
    return jsonify({'success': success, 'result': result, 'message': result if not success else None})

# Domain and environment variables
@app.route('/server/<server_id>/domain', methods=['GET', 'POST', 'DELETE'])
@login_required
def server_domain(server_id):
    srv = server_manager.servers.get(server_id)
    if not srv or srv.get('user_id') != session['user_id']:
        return jsonify({'success': False, 'message': 'Access denied'}), 403
    if request.method == 'DELETE':
        DomainManager.stop(server_id)
        return jsonify({'success': True, 'url': None})
    if request.method == 'POST':
        ok, result = DomainManager.start(server_id)
        return jsonify({'success': ok, 'url': result if ok else None, 'message': None if ok else result})
    return jsonify({'success': True, 'url': DomainManager.url(server_id)})

@app.route('/server/<server_id>/env', methods=['GET', 'POST'])
@login_required
def server_env_vars(server_id):
    srv = server_manager.servers.get(server_id)
    if not srv or srv.get('user_id') != session['user_id']:
        return jsonify({'success': False, 'message': 'Access denied'}), 403
    old = srv.get('env') or {}
    secret = set(srv.get('env_secret') or [])
    mask = '********'
    if request.method == 'GET':
        items = [{'key': k, 'value': mask if k in secret else v, 'secret': k in secret} for k, v in old.items()]
        text = chr(10).join(f"{i['key']}={i['value']}" for i in items)
        return jsonify({'success': True, 'text': text, 'items': items})
    data = request.get_json(silent=True) or {}
    if 'key' in data or 'delete' in data:
        env = dict(old)
        if 'delete' in data:
            env.pop(data['delete'], None)
            secret.discard(data['delete'])
        else:
            key, value = str(data['key']).strip(), str(data.get('value', ''))
            if not ENV_KEY_RE.fullmatch(key) or chr(0) in value:
                return jsonify({'success': False, 'message': 'Key can use letters, numbers and _ (not starting with a number)'})
            env[key] = value
            secret.discard(key)
            if data.get('secret'):
                secret.add(key)
        srv['env'] = env
        srv['env_secret'] = sorted(secret)
        server_manager.save_servers()
        return jsonify({'success': True, 'message': 'Saved. Restart the server to apply.'})
    env = {}
    for number, line in enumerate(str(data.get('text', '')).splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        key, sep, value = line.partition('=')
        key, value = key.strip(), value.strip()
        if not sep or not ENV_KEY_RE.fullmatch(key) or chr(0) in value:
            return jsonify({'success': False, 'message': f'Line {number} must look like NAME=value'})
        if len(value) > 1 and value[0] == value[-1] and value[0] in '"' + "'":
            value = value[1:-1]
        env[key] = old[key] if key in secret and value == mask else value
    srv['env'] = env
    srv['env_secret'] = sorted(secret & set(env))
    server_manager.save_servers()
    return jsonify({'success': True, 'message': 'Saved. Restart the server to apply.'})

# Dependency management routes
@app.route('/server/<server_id>/dependencies')
@login_required
def dependency_management(server_id):
    if server_id not in server_manager.servers:
        return redirect(url_for('index'))
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return "Access denied", 403
    
    server = server_manager.servers[server_id]
    
    DEPENDENCY_HTML = '''
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Dependency Management - {{ server.name }}</title>
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
        <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css" rel="stylesheet">
        <style>
            :root {
                --bg-color: #f8f9fa;
                --card-bg: #ffffff;
                --text-color: #212529;
                --border-color: #dee2e6;
                --primary-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            }

            [data-theme="dark"] {
                --bg-color: #121212;
                --card-bg: #1e1e1e;
                --text-color: #e9ecef;
                --border-color: #343a40;
            }

            body {
                background-color: var(--bg-color);
                color: var(--text-color);
                font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            }
            .navbar {
                background: var(--primary-gradient);
            }
            .card {
                background-color: var(--card-bg);
                border: 1px solid var(--border-color);
                border-radius: 15px;
                box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
            }
            .terminal {
                background-color: #1e1e1e;
                color: #00ff00;
                font-family: 'Courier New', monospace;
                padding: 15px;
                border-radius: 5px;
                height: 400px;
                overflow-y: auto;
                white-space: pre-wrap;
                font-size: 12px;
            }
            .btn-gradient {
                background: var(--primary-gradient);
                border: none;
                color: white;
            }
        </style>
    </head>
    <body>
        <nav class="navbar navbar-expand-lg navbar-dark">
            <div class="container">
                <a class="navbar-brand" href="/">
                    <i class="fas fa-server me-2"></i>
                    SR TECH HOSTING
                </a>
                <div class="navbar-nav ms-auto">
                    <a class="nav-link" href="/server/{{ server.id }}">
                        <i class="fas fa-arrow-left me-1"></i>Back to Server
                    </a>
                </div>
            </div>
        </nav>

        <div class="container mt-4">
            <div class="row">
                <div class="col-md-8">
                    <div class="card">
                        <div class="card-header">
                            <h4 class="mb-0"><i class="fas fa-boxes me-2"></i>Dependency Management - {{ server.name }}</h4>
                        </div>
                        <div class="card-body">
                            <div class="alert alert-info">
                                <h6><i class="fas fa-info-circle me-2"></i>Auto Dependency Installer</h6>
                                <p class="mb-0">
                                    The system automatically checks for <code>requirements.txt</code> and installs 
                                    dependencies when the server is created. You can also manually install dependencies here.
                                </p>
                            </div>

                            <div class="row mb-4">
                                <div class="col-md-6">
                                    <div class="card">
                                        <div class="card-header">
                                            <h6 class="mb-0">Installation Status</h6>
                                        </div>
                                        <div class="card-body">
                                            {% if server.install_success %}
                                                <div class="alert alert-success">
                                                    <i class="fas fa-check-circle me-2"></i>
                                                    <strong>Success:</strong> {{ server.install_message }}
                                                </div>
                                            {% else %}
                                                <div class="alert alert-danger">
                                                    <i class="fas fa-exclamation-circle me-2"></i>
                                                    <strong>Failed:</strong> {{ server.install_message }}
                                                </div>
                                            {% endif %}
                                            
                                            <div class="d-grid gap-2">
                                                <button class="btn btn-primary" onclick="installDependencies()">
                                                    <i class="fas fa-redo me-2"></i>Re-install Dependencies
                                                </button>
                                                <a href="/server/{{ server.id }}/install_logs" class="btn btn-outline-info" target="_blank">
                                                    <i class="fas fa-scroll me-2"></i>View Installation Logs
                                                </a>
                                            </div>
                                        </div>
                                    </div>
                                </div>
                                <div class="col-md-6">
                                    <div class="card">
                                        <div class="card-header">
                                            <h6 class="mb-0">Install Specific Package</h6>
                                        </div>
                                        <div class="card-body">
                                            <div class="input-group mb-3">
                                                <input type="text" class="form-control" id="packageName" placeholder="Package name (e.g., flask, requests  or  npm install telegraf)">
                                                <button class="btn btn-success" onclick="installPackage()">
                                                    <i class="fas fa-download me-2"></i>Install
                                                </button>
                                            </div>
                                            <small class="text-muted">
                                                Example: flask, django, requests, numpy, pandas, etc.
                                            </small>
                                        </div>
                                    </div>
                                </div>
                            </div>

                            <div class="card">
                                <div class="card-header">
                                    <h6 class="mb-0"><i class="fas fa-terminal me-2"></i>Installation Output</h6>
                                </div>
                                <div class="card-body">
                                    <div class="terminal" id="install-output">
                                        Click "Re-install Dependencies" or "Install" button to see output here.
                                    </div>
                                </div>
                            </div>
                        </div>
                    </div>
                </div>
                <div class="col-md-4">
                    <div class="card">
                        <div class="card-header">
                            <h6 class="mb-0"><i class="fas fa-lightbulb me-2"></i>Tips & Information</h6>
                        </div>
                        <div class="card-body">
                            <h6>How it works:</h6>
                            <ul>
                                <li>Automatically detects <code>requirements.txt</code></li>
                                <li>Installs packages using <code>pip install -r requirements.txt</code></li>
                                <li>Logs all installation output</li>
                                <li>Supports manual package installation</li>
                            </ul>
                            
                            <h6>Common requirements.txt format:</h6>
                            <pre class="bg-dark text-light p-2 rounded">flask==2.3.3
django==4.2.7
requests>=2.31.0
numpy
pandas</pre>
                            
                            <div class="alert alert-warning mt-3">
                                <i class="fas fa-exclamation-triangle me-2"></i>
                                <strong>Note:</strong> Installation may fail if:
                                <ul class="mb-0 mt-2">
                                    <li>Internet connection is unavailable</li>
                                    <li>Package name is incorrect</li>
                                    <li>Version conflicts exist</li>
                                    <li>System permissions are insufficient</li>
                                </ul>
                            </div>
                        </div>
                    </div>
                </div>
            </div>
        </div>

        <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
        <script>
            const serverId = '{{ server.id }}';
            
            function installDependencies() {
                const output = document.getElementById('install-output');
                output.textContent = '📦 Installing dependencies... Please wait...\\n';
                
                fetch(`/server/${serverId}/install_dependencies`, {
                    method: 'POST'
                })
                .then(response => response.json())
                .then(data => {
                    output.textContent += '\\n' + (data.log_content || data.message);
                    
                    if (data.success) {
                        output.textContent += '\\n✅ Installation completed successfully!';
                    } else {
                        output.textContent += '\\n❌ Installation failed!';
                    }
                    
                    setTimeout(() => {
                        location.reload();
                    }, 3000);
                })
                .catch(error => {
                    output.textContent += '\\n❌ Error: ' + error.message;
                });
            }
            
            function installPackage() {
                const packageName = document.getElementById('packageName').value.trim();
                if (!packageName) {
                    alert('Please enter a package name');
                    return;
                }
                
                const output = document.getElementById('install-output');
                output.textContent = `📦 Installing ${packageName}... Please wait...\\n`;
                
                fetch(`/server/${serverId}/install_package`, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                    },
                    body: JSON.stringify({ package: packageName })
                })
                .then(response => response.json())
                .then(data => {
                    output.textContent += '\\n' + (data.log_content || data.message);
                    
                    if (data.success) {
                        output.textContent += `\\n✅ ${packageName} installed successfully!`;
                    } else {
                        output.textContent += `\\n❌ Failed to install ${packageName}!`;
                    }
                    
                    document.getElementById('packageName').value = '';
                })
                .catch(error => {
                    output.textContent += '\\n❌ Error: ' + error.message;
                });
            }
        </script>
    </body>
    </html>
    '''
    
    return render_template_string(DEPENDENCY_HTML, server=server)

@app.route('/server/<server_id>/install_dependencies', methods=['POST'])
@login_required
def install_dependencies(server_id):
    if server_id not in server_manager.servers:
        return jsonify({'success': False, 'message': 'Server not found'})
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return jsonify({'success': False, 'message': 'Access denied'})
    
    success, message, log_content = server_manager.install_dependencies_now(server_id)
    return jsonify({
        'success': success,
        'message': message,
        'log_content': log_content
    })

@app.route('/server/<server_id>/install_package', methods=['POST'])
@login_required
def install_package(server_id):
    if server_id not in server_manager.servers:
        return jsonify({'success': False, 'message': 'Server not found'})
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return jsonify({'success': False, 'message': 'Access denied'})
    
    data = request.get_json()
    package_name = data.get('package')
    
    if not package_name:
        return jsonify({'success': False, 'message': 'No package name provided'})
    
    success, message, log_content = server_manager.install_specific_package(server_id, package_name)
    return jsonify({
        'success': success,
        'message': message,
        'log_content': log_content
    })

@app.route('/server/<server_id>/install_logs')
@login_required
def get_install_logs(server_id):
    if server_id not in server_manager.servers:
        return "Server not found"
    
    if server_manager.servers[server_id].get('user_id') != session['user_id']:
        return "Access denied"
    
    logs = server_manager.get_install_logs(server_id)
    return f'<pre>{logs}</pre>'

@app.route('/system_stats')
def system_stats():
    try:
        cpu_percent = psutil.cpu_percent(interval=1)
        memory = psutil.virtual_memory()
        disk = psutil.disk_usage('/')
        
        ram_usage = memory.percent
        ram_total = round(memory.total / (1024 ** 3), 2)
        ram_used = round(memory.used / (1024 ** 3), 2)
        
        disk_usage = disk.percent
        disk_total = round(disk.total / (1024 ** 3), 2)
        disk_used = round(disk.used / (1024 ** 3), 2)
        
        uptime_seconds = time.time() - psutil.boot_time()
        uptime_days = int(uptime_seconds // (24 * 3600))
        uptime_hours = int((uptime_seconds % (24 * 3600)) // 3600)
        uptime_minutes = int((uptime_seconds % 3600) // 60)
        uptime = f"{uptime_days}d {uptime_hours}h {uptime_minutes}m"
        
        return jsonify({
            'cpu_percent': cpu_percent,
            'ram_usage': ram_usage,
            'ram_total': ram_total,
            'ram_used': ram_used,
            'disk_usage': disk_usage,
            'disk_total': disk_total,
            'disk_used': disk_used,
            'uptime': uptime
        })
    except Exception as e:
        return jsonify({
            'cpu_percent': 0,
            'ram_usage': 0,
            'ram_total': 0,
            'ram_used': 0,
            'disk_usage': 0,
            'disk_total': 0,
            'disk_used': 0,
            'uptime': 'Unknown',
            'error': str(e)
        })

@app.route('/admin')
@admin_required
def admin_dashboard():
    all_users = user_manager.get_all_users()
    vip_plans = user_manager.vip_manager.get_all_plans()
    
    total_users = len(all_users)
    total_servers = len(server_manager.servers)
    running_servers = sum(1 for server in server_manager.servers.values() if server['status'] == 'running')
    free_users = sum(1 for user in all_users.values() if user['vip_plan'] == 'free')
    vip_users = total_users - free_users
    
    server_counts = {}
    for user_id in all_users:
        server_counts[user_id] = server_manager.get_user_server_count(user_id)
    
    return render_template_string(
        ADMIN_DASHBOARD_HTML,
        all_users=all_users,
        vip_plans=vip_plans,
        total_users=total_users,
        total_servers=total_servers,
        running_servers=running_servers,
        free_users=free_users,
        vip_users=vip_users,
        server_counts=server_counts,
        user_manager=user_manager
    )

@app.route('/admin/set_user_vip', methods=['POST'])
@admin_required
def admin_set_user_vip():
    data = request.get_json()
    user_id = data.get('user_id')
    plan_id = data.get('plan_id')
    
    limit = str(data.get('max_servers') or '').strip()
    if limit and not (limit.isdecimal() and 0 <= int(limit) <= 100):
        return jsonify({'success': False, 'message': 'Server limit must be a number from 0 to 100'})
    
    success, message = user_manager.set_vip_plan(user_id, plan_id)
    if success:
        if limit:
            user = user_manager.get_user(user_id)
            user['max_servers'] = user['custom_max_servers'] = int(limit)
        user_manager.save_users()
    
    return jsonify({'success': success, 'message': message})

@app.route('/admin/update_vip_plan', methods=['POST'])
@admin_required
def admin_update_vip_plan():
    data = request.get_json()
    plan_id = data.get('plan_id')
    max_servers = data.get('max_servers')
    price = data.get('price')
    
    success = user_manager.vip_manager.update_plan(plan_id, {
        'max_servers': max_servers,
        'price': price
    })
    
    return jsonify({'success': success, 'message': 'VIP plan updated' if success else 'Failed to update VIP plan'})

@app.route('/admin/reset_password', methods=['POST'])
@admin_required
def admin_reset_password():
    user = user_manager.get_user((request.get_json(silent=True) or {}).get('user_id'))
    if not user:
        return jsonify({'success': False, 'message': 'User not found'})
    password = secrets.token_urlsafe(6)
    user['password'] = user_manager.hash_password(password)
    user.pop('reset_requested', None)
    user_manager.save_users()
    return jsonify({'success': True, 'password': password})

MAIL_FILE = 'mail.json'
reset_codes = {}

def load_mail():
    try:
        with open(MAIL_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}

def mail_ready(cfg):
    return bool(cfg.get('script_url') or (cfg.get('email') and cfg.get('app_password')))

def send_mail(to, subject, body):
    '''Send from the admin's Gmail: Apps Script (HTTPS) if set, else SMTP.'''
    cfg = load_mail()
    if cfg.get('script_url'):
        import urllib.request
        data = json.dumps({'secret': cfg.get('secret'), 'to': to, 'subject': subject, 'body': body}).encode()
        req = urllib.request.Request(cfg['script_url'], data=data, headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=30) as r:
            answer = r.read().decode(errors='ignore').strip()
        if answer != 'ok':
            raise RuntimeError('Apps Script did not answer ok. Check the URL, secret and access setting.')
        return
    import smtplib
    from email.message import EmailMessage
    msg = EmailMessage()
    msg['From'], msg['To'], msg['Subject'] = cfg['email'], to, subject
    msg.set_content(body)
    with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=30) as smtp:
        smtp.login(cfg['email'], cfg['app_password'])
        smtp.send_message(msg)

def send_mail_later(to, subject, body):
    def run():
        try:
            send_mail(to, subject, body)
        except Exception as e:
            print(f'Email not sent: {e}')
    threading.Thread(target=run, daemon=True).start()

@app.route('/admin/mail_settings', methods=['GET', 'POST'])
@admin_required
def admin_mail_settings():
    cfg = load_mail()
    cfg.setdefault('secret', secrets.token_urlsafe(18))
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        cfg['email'] = str(data.get('email', '')).strip()
        cfg['script_url'] = str(data.get('script_url', '')).strip()
        password = str(data.get('app_password', '')).replace(' ', '')
        if password:
            cfg['app_password'] = password
        if cfg['script_url'] and not cfg['script_url'].startswith('https://script.google.com/'):
            return jsonify({'success': False, 'message': 'The Apps Script URL must start with https://script.google.com/'})
    with open(MAIL_FILE, 'w') as f:
        json.dump(cfg, f)
    if request.method == 'POST':
        if data.get('test'):
            try:
                send_mail(cfg['email'], 'SR TECH HOSTING test', 'Email is working.')
            except Exception as e:
                return jsonify({'success': False, 'message': f'Saved, but the test failed: {e}'})
            return jsonify({'success': True, 'message': 'Test email sent. Check your inbox.'})
        return jsonify({'success': True, 'message': 'Saved.'})
    return jsonify({'email': cfg.get('email', ''), 'script_url': cfg.get('script_url', ''),
                    'has_password': bool(cfg.get('app_password')), 'secret': cfg['secret']})

FORGOT_HTML = '''
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Forgot Password - SR TECH HOSTING</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
</head>
<body class="bg-light">
    <div class="container py-5" style="max-width: 420px;">
        <div class="card p-4">
            <h4 class="mb-3">Forgot password</h4>
            {% if message %}<div class="alert alert-info">{{ message }}</div>{% endif %}
            {% if step == 'send' %}
            <form method="POST">
                <label class="form-label" for="username">Username</label>
                <input class="form-control mb-3" id="username" name="username" required>
                <label class="form-label" for="email">Account email</label>
                <input class="form-control mb-3" type="email" id="email" name="email" required>
                <button class="btn btn-primary w-100">Send code</button>
            </form>
            {% elif step == 'code' %}
            <form method="POST">
                <input type="hidden" name="username" value="{{ username }}">
                <label class="form-label" for="code">6-digit code</label>
                <input class="form-control mb-3" id="code" name="code" inputmode="numeric" maxlength="6" required>
                <label class="form-label" for="password">New password</label>
                <input class="form-control mb-3" type="password" id="password" name="password" minlength="6" required>
                <button class="btn btn-primary w-100">Change password</button>
            </form>
            {% endif %}
            <a class="btn btn-outline-info w-100 mt-3" href="https://t.me/sellerbuyer69" target="_blank" rel="noopener">Message admin</a>
            <a class="d-block text-center mt-3" href="{{ url_for('login') }}">Back to login</a>
        </div>
    </div>
</body>
</html>
'''

def find_user(username):
    name = username.strip().lower()
    return next(((uid, u) for uid, u in user_manager.users.items() if u['username'].lower() == name), (None, None))

@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    def page(step, message='', username=''):
        return render_template_string(FORGOT_HTML, step=step, message=message, username=username)

    if request.method == 'GET':
        return page('send')
    if not mail_ready(load_mail()):
        return page('send', 'Email is not set up yet. Please message the admin.')
    username = request.form.get('username', '')
    uid, user = find_user(username)
    now = time.time()

    if 'code' not in request.form:
        email = request.form.get('email', '').strip().lower()
        if user and email and (user.get('email') or '').strip().lower() == email:
            old = reset_codes.get(uid, {})
            sent = [t for t in old.get('sent', []) if now - t < 3600]
            if len(sent) < 5 and (not sent or now - sent[-1] >= 60):
                code = f'{secrets.randbelow(1000000):06d}'
                reset_codes[uid] = {'hash': user_manager.hash_password(code), 'expires': now + 600,
                                    'tries': 0, 'sent': sent + [now]}
                send_mail_later(user['email'], 'Your password reset code',
                                f'Username: {user["username"]}. Code: {code}. It works for 10 minutes.')
        return page('code', 'If the username and email match, a code was sent. Check Inbox and Spam.', username)

    entry = reset_codes.get(uid)
    password = request.form.get('password', '')
    if len(password) < 6:
        return page('code', 'Password must be at least 6 characters.', username)
    if entry and now < entry['expires'] and entry['tries'] < 5:
        entry['tries'] += 1
        if secrets.compare_digest(user_manager.hash_password(request.form['code'].strip()), entry['hash']):
            user['password'] = user_manager.hash_password(password)
            user.pop('reset_requested', None)
            user_manager.save_users()
            entry['expires'] = 0
            return page('done', 'Password changed. You can log in now.')
    return page('code', 'Wrong or expired code.', username)

@app.route('/admin/user_servers/<user_id>')
@admin_required
def admin_user_servers(user_id):
    servers = [{'id': sid, 'name': srv.get('name', sid), 'status': srv.get('status', '')}
               for sid, srv in server_manager.servers.items() if srv.get('user_id') == user_id]
    return jsonify({'servers': servers})

@app.route('/admin/delete_server', methods=['POST'])
@admin_required
def admin_delete_server():
    server_id = (request.get_json(silent=True) or {}).get('server_id')
    return jsonify({'success': server_manager.delete_server(server_id)})

@app.route('/admin/delete_user', methods=['POST'])
@admin_required
def admin_delete_user():
    data = request.get_json()
    user_id = data.get('user_id')
    
    if user_id == session['user_id']:
        return jsonify({'success': False, 'message': 'Cannot delete your own account'})
    
    user = user_manager.get_user(user_id)
    if not user:
        return jsonify({'success': False, 'message': 'User not found'})
    
    if user.get('is_admin'):
        return jsonify({'success': False, 'message': 'Cannot delete admin user'})
    
    user_servers = server_manager.get_user_servers(user_id)
    for server_id in user_servers:
        server_manager.delete_server(server_id)
    
    if user.get('profile_pic'):
        profile_pic_path = os.path.join(PROFILE_PICS_FOLDER, user['profile_pic'])
        if os.path.exists(profile_pic_path):
            os.remove(profile_pic_path)
    
    del user_manager.users[user_id]
    user_manager.save_users()
    
    return jsonify({'success': True, 'message': 'User deleted successfully'})

@app.route('/profile')
@login_required
def profile():
    user_id = session['user_id']
    user = user_manager.get_user(user_id)
    return render_template_string(PROFILE_HTML, user=user)

@app.route('/upload_avatar', methods=['POST'])
@login_required
def upload_avatar():
    user_id = session['user_id']
    user = user_manager.get_user(user_id)
    
    if 'avatar' not in request.files:
        return jsonify({'success': False, 'message': 'No file uploaded'})
    
    file = request.files['avatar']
    if file.filename == '':
        return jsonify({'success': False, 'message': 'No file selected'})
    
    if file and allowed_file(file.filename):
        try:
            img = Image.open(file.stream)
            img = img.resize((150, 150))
            
            avatar_filename = f"{user_id}.png"
            avatar_path = os.path.join(PROFILE_PICS_FOLDER, avatar_filename)
            img.save(avatar_path, 'PNG')
            
            user['profile_pic'] = avatar_filename
            user_manager.save_users()
            
            return jsonify({'success': True, 'message': 'Avatar updated successfully'})
        except Exception as e:
            return jsonify({'success': False, 'message': f'Error processing image: {str(e)}'})
    
    return jsonify({'success': False, 'message': 'Invalid file type'})

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in {'png', 'jpg', 'jpeg', 'gif'}

@app.route('/profile_pic/<user_id>')
def get_profile_pic(user_id):
    user = user_manager.get_user(user_id)
    if not user or not user.get('profile_pic'):
        avatar_data = generate_default_avatar(user['username'] if user else 'User')
        return send_file(BytesIO(avatar_data), mimetype='image/png')
    
    avatar_path = os.path.join(PROFILE_PICS_FOLDER, user['profile_pic'])
    if os.path.exists(avatar_path):
        return send_file(avatar_path, mimetype='image/png')
    else:
        avatar_data = generate_default_avatar(user['username'])
        return send_file(BytesIO(avatar_data), mimetype='image/png')

@app.route('/update_profile', methods=['POST'])
@login_required
def update_profile():
    user_id = session['user_id']
    user = user_manager.get_user(user_id)
    
    username = request.form.get('username')
    email = request.form.get('email')
    theme = request.form.get('theme')
    language = request.form.get('language')
    custom_css = request.form.get('custom_css')
    
    if username != user['username']:
        for existing_user in user_manager.users.values():
            if existing_user['username'].lower() == username.lower() and existing_user['id'] != user_id:
                return jsonify({'success': False, 'message': 'Username already taken'})
    
    updates = {
        'username': username,
        'email': email,
        'theme': theme,
        'language': language,
        'custom_css': custom_css
    }
    
    if user_manager.update_user(user_id, updates):
        return jsonify({'success': True, 'message': 'Profile updated successfully'})
    else:
        return jsonify({'success': False, 'message': 'Failed to update profile'})

@app.route('/change_password', methods=['POST'])
@login_required
def change_password():
    user_id = session['user_id']
    user = user_manager.get_user(user_id)
    
    current_password = request.form.get('current_password')
    new_password = request.form.get('new_password')
    
    if user_manager.hash_password(current_password) != user['password']:
        return jsonify({'success': False, 'message': 'Current password is incorrect'})
    
    updates = {
        'password': user_manager.hash_password(new_password)
    }
    
    if user_manager.update_user(user_id, updates):
        return jsonify({'success': True, 'message': 'Password changed successfully'})
    else:
        return jsonify({'success': False, 'message': 'Failed to change password'})

def setup_admin(marker='.admin_ready'):
    """Set the admin login to Siam69 once; later password changes are kept."""
    if os.path.exists(marker):
        return
    users = user_manager.users.values()
    admin = (next((u for u in users if u['username'].lower() == 'siam69'), None)
             or next((u for u in users if u.get('is_admin')), None))
    if not admin:
        _, user_id = user_manager.create_user('Siam69', os.environ.get('ADMIN_PASSWORD') or 'Siam69')
        admin = user_manager.users[user_id]
    admin.update({'username': 'Siam69', 'password': user_manager.hash_password(os.environ.get('ADMIN_PASSWORD') or 'Siam69'),
                  'is_admin': True, 'is_vip': True, 'vip_plan': 'enterprise', 'max_servers': 100})
    user_manager.save_users()
    open(marker, 'w').close()
    print('Admin login ready. Username: Siam69')

def reset_admin_from_file(path='reset_admin.txt'):
    """Put a new password in reset_admin.txt and restart to reset the admin login."""
    if not os.path.isfile(path):
        return
    with open(path, encoding='utf-8-sig') as f:
        password = f.read().strip()
    if len(password) < 6:
        print('reset_admin.txt: password must be at least 6 characters')
        return
    admins = [u for u in user_manager.users.values() if u.get('is_admin')]
    if not admins:
        named = [u for u in user_manager.users.values() if u['username'].lower() == 'admin']
        if not named:
            user_manager.create_user('admin', password)
            named = [u for u in user_manager.users.values() if u['username'].lower() == 'admin']
        named[0].update({'is_admin': True, 'max_servers': 100})
        admins = named
    for u in admins:
        u['password'] = user_manager.hash_password(password)
        print('Password reset. Login username:', u['username'])
    user_manager.save_users()
    os.remove(path)

if __name__ == '__main__':
    # Create default admin user if none exists
    if not any(user.get('is_admin') for user in user_manager.users.values()):
        # Create Siam69 admin user (Rifat)
        admin_password = os.environ.get('ADMIN_PASSWORD') or 'Siam69'
        created, admin_user_id = user_manager.create_user('Siam69', admin_password, 'admin@example.com')
        if not created:
            admin_user_id = next(uid for uid, u in user_manager.users.items() if u['username'].lower() == 'siam69')
            user_manager.update_user(admin_user_id, {'password': user_manager.hash_password(admin_password)})
        user_manager.update_user(admin_user_id, {
            'is_admin': True, 
            'max_servers': 100,
            'is_vip': True,
            'vip_plan': 'enterprise'
        })
        print("🔧 Created admin user: Siam69 (Rifat/Siam69)")
        print("💰 For premium features contact: t.me/sellerbuyer69")
    
    # Hosting platforms (bot-hosting.net, Pterodactyl, Render...) give the port via env
    _env_port = os.environ.get('PORT') or os.environ.get('SERVER_PORT') or os.environ.get('SERVER_PORT'.lower())
    if _env_port and str(_env_port).isdigit():
        PORT = int(_env_port)
    else:
        PORT = get_available_port(50005)
    print(f"🚀 Starting SR TECH HOSTING Control Panel on port {PORT}...")
    print(f"📊 Access the application at: http://localhost:{PORT}")
    print(f"🔐 Login system enabled")
    print(f"🆓 Free users: 1 server")
    print(f"👑 VIP system with admin management")
    print(f"📦 AUTO DEPENDENCY INSTALLER ENABLED!")
    print(f"⚡ ALL SCRIPT RUN: ZIP upload -> loading 1-100% -> auto requirements install -> Start -> missing packages via Packages page")
    print(f"   ✓ Automatic requirements.txt installation")
    print(f"   ✓ Manual package installation")
    print(f"   ✓ Installation logging and monitoring")
    print(f"👤 User profiles with avatars and customization")
    print(f"⚡ All features: File Editor, Terminal, Server Management, VIP System")
    print(f"🔧 Admin panel for user and VIP management")
    
    setup_admin()
    reset_admin_from_file()
    ensure_node()
    try:
        app.run(debug=False, host='0.0.0.0', port=PORT, use_reloader=False)
    except OSError as e:
        if "Address already in use" in str(e) and not (os.environ.get('PORT') or os.environ.get('SERVER_PORT')):
            print(f"❌ Port {PORT} is busy. Trying next available port...")
            PORT = get_available_port(PORT + 1)
            print(f"🔄 Switching to port: {PORT}")
            app.run(debug=False, host='0.0.0.0', port=PORT, use_reloader=False)
        else:
            raise e
