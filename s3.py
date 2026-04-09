from flask import Flask, render_template_string, request, redirect, url_for, send_file, jsonify, session
import boto3
from botocore.exceptions import ClientError
import os
from dotenv import load_dotenv
import io
import threading
import time
import uuid
import base64
import mimetypes
from werkzeug.utils import secure_filename

# 加载环境变量
load_dotenv()

# 初始化 Flask 应用
app = Flask(__name__)
app.secret_key = os.urandom(24)  # 设置session密钥

# 初始化 S3 客户端
s3_client = boto3.client(
    's3',
    aws_access_key_id=os.getenv('AWS_ACCESS_KEY_ID'),
    aws_secret_access_key=os.getenv('AWS_SECRET_ACCESS_KEY'),
    region_name=os.getenv('AWS_REGION')
)
# 调试信息：打印环境变量
bucket_env = os.getenv('S3_BUCKET_NAME')
print(f"原始环境变量: {bucket_env}")

# 处理环境变量为空的情况
if bucket_env:
    S3_BUCKET = bucket_env.split(',')[0]  # 使用第一个存储桶作为默认值
    S3_BUCKETS = [bucket.strip() for bucket in bucket_env.split(',')]  # 所有存储桶列表
else:
    S3_BUCKET = ''  # 空值处理
    S3_BUCKETS = []  # 空列表
    print("[WARNING] S3_BUCKET_NAME环境变量为空，请检查.env文件")

print(f"解析后的S3_BUCKET: {S3_BUCKET}")
print(f"解析后的S3_BUCKETS: {S3_BUCKETS}")

# 定义 S3 权限选项（Canned ACL）
ACL_OPTIONS = [
    ('private', '私有（仅自己访问）'),
    ('public-read', '公共可读（所有人可下载）'),
    ('public-read-write', '公共可读写（所有人可上传/删除）'),
    ('authenticated-read', '仅认证用户可读')
]

# 全局变量存储上传进度
upload_progress = {}

class ProgressCallback:
    def __init__(self, upload_id, filename):
        self.upload_id = upload_id
        self.filename = filename
        self._seen_so_far = 0
        self._lock = threading.Lock()
    
    def __call__(self, bytes_amount):
        with self._lock:
            self._seen_so_far += bytes_amount
            upload_progress[self.upload_id] = {
                'filename': self.filename,
                'progress': min(100, (self._seen_so_far / self.file_size) * 100),
                'bytes_transferred': self._seen_so_far,
                'status': 'uploading'
            }

class FileNode:
    def __init__(self, name, key=None, is_folder=False, size=0, last_modified=None):
        self.name = name
        self.key = key
        self.is_folder = is_folder
        self.size = size
        self.last_modified = last_modified
        self.children = []

def build_file_tree(files, current_path=''):
    """
    构建文件树结构
    :param files: S3对象列表
    :param current_path: 当前路径，用于筛选
    :return: 根节点列表
    """
    root_nodes = []
    folder_nodes = {}
    
    # 筛选当前路径下的文件
    for file in files:
        key = file['Key']
        
        # 如果指定了路径，只显示该路径下的文件
        if current_path:
            if not key.startswith(current_path):
                continue
            # 排除当前路径本身
            if key == current_path.rstrip('/') + '/':
                continue
            # 移除当前路径前缀
            relative_key = key[len(current_path):].lstrip('/')
        else:
            relative_key = key
        
        # 跳过子目录中的文件（只显示当前层级）
        if '/' in relative_key:
            folder_name = relative_key.split('/')[0]
            if folder_name not in folder_nodes:
                folder_node = FileNode(
                    name=folder_name,
                    key=os.path.join(current_path, folder_name) + '/',
                    is_folder=True
                )
                folder_nodes[folder_name] = folder_node
                root_nodes.append(folder_node)
        else:
            # 文件
            file_size = round(file['Size'] / 1024 / 1024, 2)
            file_node = FileNode(
                name=relative_key,
                key=key,
                is_folder=False,
                size=file_size,
                last_modified=file['LastModified']
            )
            root_nodes.append(file_node)
    
    # 排序：文件夹在前，按名称排序
    root_nodes.sort(key=lambda x: (not x.is_folder, x.name.lower()))
    
    return root_nodes

def get_breadcrumb(path):
    """
    生成面包屑导航
    :param path: 当前路径
    :return: 面包屑列表
    """
    breadcrumb = [{'name': '根目录', 'path': ''}]
    if path:
        parts = path.strip('/').split('/')
        current_path = ''
        for part in parts:
            current_path += part + '/'
            breadcrumb.append({'name': part, 'path': current_path})
    return breadcrumb

def get_s3_url(file_key):
    """
    生成S3文件的公开URL
    :param file_key: S3对象的Key
    :return: 完整的S3 URL
    """
    current_bucket = get_current_bucket()
    return f"https://{current_bucket}.s3.{os.getenv('AWS_REGION')}.amazonaws.com.cn/{file_key}"

def get_file_icon(filename):
    """
    根据文件类型返回对应的图标
    :param filename: 文件名
    :return: SVG图标字符串
    """
    # 提取文件扩展名
    ext = os.path.splitext(filename)[1].lower()
    
    # 代码文件图标
    code_extensions = ['.html', '.xml', '.js', '.css', '.py', '.java', '.c', '.cpp', '.cs', '.php', '.rb', '.go', '.ts', '.jsx', '.tsx']
    if ext in code_extensions:
        return '<svg width="20" height="20" viewBox="0 0 48 48" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M16 13L4 25.4322L16 37" stroke="#2d303d" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><path d="M32 13L44 25.4322L32 37" stroke="#2d303d" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><path d="M28 4L21 44" stroke="#2d303d" stroke-width="2" stroke-linecap="round"/></svg>'
    
    # JSON文件图标
    if ext == '.json':
        return '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24"><path fill="currentColor" d="M14 15v4h-1v-4z"/><path fill="currentColor" d="M21 6.586V11h2v12H1V11h2V1h12.414zM2.667 13v2H4v4H2v2h2.8c.726 0 1.2-.61 1.2-1.214V13zm5.083 0c-.572 0-.906.39-1.041.622a1.6 1.6 0 0 0-.209.807v2.142c0 .264.06.551.209.807c.135.231.469.622 1.041.622h.75v1h-2v2h2.75c.572 0 .906-.39 1.041-.622a1.6 1.6 0 0 0 .209-.807V17.43c0-.264-.06-.551-.209-.807c-.135-.231-.469-.622-1.041-.622H8.5v-1h2v-2zm4.625 0c-.88 0-1.375.77-1.375 1.429v5.142c0 .66.494 1.429 1.375 1.429h2.25l.16-.009c.78-.087 1.215-.801 1.215-1.42V14.43c0-.66-.494-1.429-1.375-1.429zm4.125 0v8h2v-6h1v6h2v-6.571c0-.54-.378-1.429-1.333-1.429zm-2-5.5H19L14.5 3z"/></svg>'
    
    # 图片/视频文件图标
    media_extensions = ['.gif', '.jpg', '.jpeg', '.png', '.mp4', '.mov', '.avi', '.wmv', '.flv', '.webm']
    if ext in media_extensions:
        return '<svg width="20" height="20" viewBox="0 0 48 48" fill="none" xmlns="http://www.w3.org/2000/svg"><path fill-rule="evenodd" clip-rule="evenodd" d="M5 10C5 8.89543 5.89543 8 7 8L41 8C42.1046 8 43 8.89543 43 10V38C43 39.1046 42.1046 40 41 40H7C5.89543 40 5 39.1046 5 38V10Z" stroke="#2d303d" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><path fill-rule="evenodd" clip-rule="evenodd" d="M14.5 18C15.3284 18 16 17.3284 16 16.5C16 15.6716 15.3284 15 14.5 15C13.6716 15 13 15.6716 13 16.5C13 17.3284 13.6716 18 14.5 18Z" stroke="#2d303d" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><path d="M15 24L20 28L26 21L43 34V38C43 39.1046 42.1046 40 41 40H7C5.89543 40 5 39.1046 5 38V34L15 24Z" fill="none" stroke="#2d303d" stroke-width="2" stroke-linejoin="round"/></svg>'
    
    # 默认文件图标
    return '<span class="file-icon">📄</span>'

def get_all_buckets():
    """
    获取所有S3存储桶列表
    :return: 存储桶名称列表
    """
    print(f"[DEBUG] get_all_buckets函数被调用")
    print(f"[DEBUG] S3_BUCKETS类型: {type(S3_BUCKETS)}, 值: {S3_BUCKETS}")
    print(f"[DEBUG] S3_BUCKETS长度: {len(S3_BUCKETS)}")
    
    result = S3_BUCKETS if S3_BUCKETS else []
    print(f"[DEBUG] get_all_buckets返回: {result} (类型: {type(result)}, 长度: {len(result)})")
    return result  # 确保返回列表

def get_current_bucket():
    """
    获取当前使用的存储桶（优先从session获取）
    """
    if 'current_bucket' in session and session['current_bucket'] in S3_BUCKETS:
        return session['current_bucket']
    return S3_BUCKET

def switch_bucket(bucket_name):
    """
    切换存储桶
    """
    global S3_BUCKET
    print(f"[SWITCH] switch_bucket函数被调用: {get_current_bucket()} -> {bucket_name}")
    if bucket_name in S3_BUCKETS:
        session['current_bucket'] = bucket_name
        S3_BUCKET = bucket_name
        print(f"[SUCCESS] 成功切换到存储桶: {bucket_name}")
    else:
        print(f"[ERROR] 存储桶 '{bucket_name}' 不在允许列表中")
        print(f"[ERROR] 允许的存储桶列表: {S3_BUCKETS}")

# 主页：展示桶内文件 + 上传表单
@app.route('/', methods=['GET', 'POST'])
@app.route('/browse/', methods=['GET', 'POST'])
@app.route('/browse/<path:folder_path>', methods=['GET', 'POST'])
def index(folder_path=''):
    # 声明全局变量
    global S3_BUCKET
    
    # 使用session来保存当前存储桶
    if 'current_bucket' not in session:
        session['current_bucket'] = S3_BUCKET
    
    # 处理存储桶切换
    if request.method == 'GET' and 'bucket' in request.args:
        new_bucket = request.args.get('bucket')
        print(f"[SWITCH] 尝试切换存储桶: {session.get('current_bucket', S3_BUCKET)} -> {new_bucket}")
        if new_bucket in S3_BUCKETS:
            session['current_bucket'] = new_bucket
            # 同时更新全局变量S3_BUCKET
            S3_BUCKET = new_bucket
            print(f"[SUCCESS] 成功切换到存储桶: {new_bucket}")
        else:
            print(f"[ERROR] 存储桶 '{new_bucket}' 不在允许列表中")
    
    # 使用session中的存储桶
    current_bucket = session.get('current_bucket', S3_BUCKET)
    
    if request.method == 'GET':
        # 读取favicon.ico文件并转换为base64
        try:
            with open('favicon.ico', 'rb') as f:
                favicon_data = base64.b64encode(f.read()).decode()
        except Exception as e:
            print(f"[WARNING] 无法读取favicon.ico")
            favicon_data = ''
        # 获取所有存储桶列表
        all_buckets = get_all_buckets()
        print(f"[DEBUG] 模板传递前的all_buckets: {all_buckets}")
        print(f"[DEBUG] get_all_buckets()返回: {get_all_buckets()}")
        print(f"[DEBUG] S3_BUCKETS全局变量: {S3_BUCKETS}")
        print(f"[DEBUG] all_buckets类型: {type(all_buckets)}, 长度: {len(all_buckets) if all_buckets else 0}")
        print(f"[DEBUG] 当前活跃存储桶: {S3_BUCKET}")
        
        # 读取 S3 桶内所有文件
        try:
            response = s3_client.list_objects_v2(Bucket=current_bucket)
            files = response.get('Contents', [])  # 无文件时返回空列表
            
            # 构建文件树结构
            file_nodes = build_file_tree(files, folder_path)
            
            # 生成面包屑导航
            breadcrumb = get_breadcrumb(folder_path)
            
        except ClientError as e:
            file_nodes = []
            breadcrumb = []
            error_msg = f"获取文件列表失败：{e.response['Error']['Message']}"
        else:
            error_msg = None
        
        # 添加更多调试日志
        print(f"[RENDER] 渲染模板 - 当前存储桶: {current_bucket}")
        print(f"[RENDER] 传递给模板的存储桶列表: {all_buckets}")
        print(f"[RENDER] 当前文件夹路径: {folder_path}")
        print(f"[RENDER] 文件节点数量: {len(file_nodes) if 'file_nodes' in locals() else 0}")
        
        # 定义传递给模板的变量
        bucket_name = current_bucket
        
        # 添加更多调试日志
        print(f"[RENDER] 准备渲染模板")
        print(f"[RENDER] 模板变量all_buckets: {all_buckets} (类型: {type(all_buckets)}, 长度: {len(all_buckets)})")
        print(f"[RENDER] 模板变量bucket_name: {bucket_name}")
        
        # 渲染 HTML 界面，确保所有必要变量都被正确传递
        return render_template_string('''
        <!DOCTYPE html>
        <html lang="zh-CN">
        <head>
            <meta charset="UTF-8">
            <title>S3 文件管理工具</title>
            <style>
                body { font-family: Arial, sans-serif; max-width: 1200px; margin: 0 auto; padding: 20px; }
                .upload-form { background: #f5f5f5; padding: 20px; border-radius: 8px; margin-bottom: 30px; }
                .file-list { margin-top: 30px; }
                .breadcrumb { margin-bottom: 20px; }
                .breadcrumb a { text-decoration: none; color: #2196F3; margin-right: 10px; }
                .breadcrumb a:hover { text-decoration: underline; }
                .breadcrumb span { color: #666; }
                table { width: 100%; border-collapse: collapse; }
                th, td { padding: 12px; text-align: left; border-bottom: 1px solid #ddd; }
                th { background: #f8f8f8; }
                .btn { padding: 8px 16px; border: none; border-radius: 4px; cursor: pointer; margin-right: 5px; }
                .btn-upload { background: #2196F3; color: white; }
                .btn-download { background: #4CAF50; color: white; }
                .btn-preview { background: #9C27B0; color: white; }
                .btn-url { background: #FF5722; color: white; }
                .btn-delete { background: #f44336; color: white; }
                .btn-folder { background: #FF9800; color: white; }
                .btn-rename { background: #17a2b8; color: white; }
                .modal { display: none; position: fixed; z-index: 1000; left: 0; top: 0; width: 100%; height: 100%; overflow: auto; background-color: rgba(0,0,0,0.4); }
                .modal-content { background-color: #fefefe; margin: 15% auto; padding: 20px; border: 1px solid #888; width: 80%; max-width: 500px; border-radius: 5px; }
                .close { color: #aaa; float: right; font-size: 28px; font-weight: bold; cursor: pointer; }
                .close:hover, .close:focus { color: black; text-decoration: none; cursor: pointer; }
                .url-display { width: 100%; padding: 10px; margin: 10px 0; border: 1px solid #ccc; border-radius: 4px; background-color: #f9f9f9; word-break: break-all; }
                .error { color: red; margin: 10px 0; }
                .folder-icon { margin-right: 5px; }
                .file-icon { margin-right: 5px; opacity: 0.7; }
                .progress-container { margin-top: 15px; display: none; }
                .progress-item { margin-bottom: 10px; }
                .progress-bar { 
                    width: 100%; 
                    height: 20px; 
                    background-color: #f0f0f0; 
                    border-radius: 10px; 
                    overflow: hidden; 
                }
                .progress-fill { 
                    height: 100%; 
                    background-color: #4CAF50; 
                    transition: width 0.3s ease; 
                }
                .progress-text { 
                    margin-top: 5px; 
                    font-size: 14px; 
                    color: #666; 
                }
            </style>
        </head>
        <body>
            <h1>S3 存储桶管理工具</h1>
            <div style="margin-bottom: 20px;">
                <label>选择存储桶：</label>
                {% for bucket in all_buckets %}
                <label style="margin-left: 20px;">
                    <input type="radio" name="bucket" value="{{ bucket }}" 
                           {% if bucket_name == bucket %}checked{% endif %} 
                           onchange="goToBucket('{{ bucket }}')">
                    {{ bucket }}桶
                </label>
                {% endfor %}
            </div>
            <h3>当前桶：{{ bucket_name }}</h3>
            
            <!-- 面包屑导航 -->
            <div class="breadcrumb">
                {% for item in breadcrumb %}
                    {% if item.path == '' %}
                        <!-- 根目录显示链接，除非在真正的根路径 / -->
                        {% if request.path != '/' %}
                            <a href="/">根目录</a>
                        {% else %}
                            <span style="font-weight: bold;">根目录</span>
                        {% endif %}
                    {% elif not loop.last %}
                        <a href="{{ url_for('index', folder_path=item.path) }}">{{ item.name }}</a>
                    {% else %}
                        <span style="font-weight: bold;">{{ item.name }}</span>
                    {% endif %}
                    {% if not loop.last %}
                        <span>></span>
                    {% endif %}
                {% endfor %}
            </div>
            
            <!-- 上传表单 -->
            <div class="upload-form">
                <h3>上传文件到当前目录</h3>
                <form id="uploadForm" enctype="multipart/form-data">
                    <div>
                        <label>选择类型：</label>
                        <div style="margin: 10px 0;">
                            <label style="margin-right: 20px;">
                                <input type="radio" name="uploadType" value="file" onchange="toggleUploadMode()">
                                文件
                            </label>
                            <label>
                                <input type="radio" name="uploadType" value="folder" checked="checked" onchange="toggleUploadMode()">
                                文件夹
                            </label>
                        </div>
                        
                        <div style="margin: 10px 0;">
                            <button type="button" id="selectButton" class="btn btn-upload">选择文件夹</button>
                            <input type="file" name="file" id="fileInput" multiple style="display: none;">
                        </div>
                        
                        <div style="margin-top: 10px; color: #666; font-size: 14px;" id="selectedName">未选择任何文件或文件夹</div>
                    </div>
                    <div style="margin: 15px 0;">
                        <label>文件权限：</label>
                        <select name="acl" style="padding: 8px;">
                            {% for value, label in acl_options %}
                                <option value="{{ value }}" {% if value == 'public-read' %}selected{% endif %}>{{ label }}</option>
                            {% endfor %}
                        </select>
                    </div>
                    <button type="submit" class="btn btn-upload">开始上传</button>
                </form>
                
                <!-- 进度显示区域 -->
                <div id="progressContainer" class="progress-container">
                    <h4>上传进度</h4>
                    <div id="progressList"></div>
                </div>
            </div>
            
            <!-- 错误提示 -->
            {% if error_msg %}
                <div class="error">{{ error_msg }}</div>
            {% endif %}
            
            <!-- 文件列表 -->
            <div class="file-list">
                <h3>当前目录内容（共 {{ file_nodes|length }} 项）</h3>
                {% if file_nodes %}
                    <table>
                        <tr>
                            <th>名称</th>
                            <th>大小</th>
                            <th>最后修改时间</th>
                            <th>操作</th>
                        </tr>
                        {% for node in file_nodes %}
                            <tr>
                                <td>
                                    {% if node.is_folder %}
                                        <span class="folder-icon">📁</span>
                                        <a href="{{ url_for('index', folder_path=node.key) }}" style="text-decoration: none; color: #2196F3; font-weight: bold;">
                                            {{ node.name }}
                                        </a>
                                    {% else %}
                                        <span class="file-icon">{{ get_file_icon(node.name)|safe }}</span>
                                        {{ node.name }}
                                    {% endif %}
                                </td>
                                <td>
                                    {% if node.is_folder %}
                                        —
                                    {% else %}
                                        {{ node.size }} MB
                                    {% endif %}
                                </td>
                                <td>
                                    {% if node.is_folder %}
                                        —
                                    {% else %}
                                        {{ node.last_modified.strftime('%Y-%m-%d %H:%M:%S') }}
                                    {% endif %}
                                </td>
                                <td>
                                    {% if node.is_folder %}
                                        <a href="{{ url_for('index', folder_path=node.key) }}">
                                            <button class="btn btn-folder">进入</button>
                                        </a>
                                        <button class="btn btn-rename" onclick="showRenameModal('{{ node.key }}', '{{ node.name }}', true)">重命名</button>
                                        <a href="{{ url_for('delete_file', filename=node.key) }}" onclick="return confirmDeleteFolder('{{ node.key }}', '{{ node.name }}')">
                                            <button class="btn btn-delete">删除</button>
                                        </a>
                                    {% else %}
                                        <a href="{{ get_s3_url(node.key) }}" target="_blank">
                                            <button class="btn btn-preview">预览</button>
                                        </a>
                                        <button class="btn btn-url" onclick="showUrl('{{ get_s3_url(node.key) }}')">查看URL</button>
                                        <a href="{{ url_for('download_file', filename=node.key) }}">
                                            <button class="btn btn-download">下载</button>
                                        </a>
                                        <button class="btn btn-rename" onclick="showRenameModal('{{ node.key }}', '{{ node.name }}', false)">重命名</button>
                                        <a href="{{ url_for('delete_file', filename=node.key) }}" onclick="return confirm('确定要删除文件吗？')">
                                            <button class="btn btn-delete">删除</button>
                                        </a>
                                    {% endif %}
                                </td>
                            </tr>
                        {% endfor %}
                    </table>
                {% else %}
                    <p>当前目录为空</p>
                {% endif %}
                
                <!-- 返回上级目录按钮（如果不在根目录） -->
                {% if folder_path %}
                    <div style="margin-top: 20px;">
                        {% if '/' in folder_path.rstrip('/') %}
                            {% set parent_path = folder_path.rstrip('/').rsplit('/', 1)[0] + '/' %}
                            <a href="{{ url_for('index', folder_path=parent_path) }}">
                                <button class="btn btn-upload">返回上级目录</button>
                            </a>
                        {% else %}
                            <!-- 如果是一级目录，直接返回根路径 -->
                            <a href="/">
                                <button class="btn btn-upload">返回上级目录</button>
                            </a>
                        {% endif %}
                    </div>
                {% endif %}
            </div>
            
            <script>
                // 跳转到指定存储桶
                function goToBucket(bucketName) {
                    console.log('切换到存储桶:', bucketName);
                    // 获取当前文件夹路径
                    const currentPath = '{{ folder_path }}';
                    if (currentPath) {
                        window.location.href = '/browse/' + encodeURIComponent(currentPath) + '?bucket=' + bucketName;
                    } else {
                        window.location.href = '/?bucket=' + bucketName;
                    }
                }
                
                // 切换上传模式
                function toggleUploadMode() {
                    const fileTypeRadio = document.querySelector('input[name="uploadType"][value="file"]');
                    const folderTypeRadio = document.querySelector('input[name="uploadType"][value="folder"]');
                    const fileInput = document.getElementById('fileInput');
                    const selectButton = document.getElementById('selectButton');
                    
                    if (folderTypeRadio.checked) {
                        // 文件夹模式
                        fileInput.setAttribute('webkitdirectory', '');
                        fileInput.setAttribute('directory', '');
                        selectButton.textContent = '选择文件夹';
                    } else {
                        // 文件模式
                        fileInput.removeAttribute('webkitdirectory');
                        fileInput.removeAttribute('directory');
                        selectButton.textContent = '选择文件';
                    }
                    
                    // 清空已选择的文件和显示
                    fileInput.value = '';
                    document.getElementById('selectedName').textContent = '未选择任何文件或文件夹';
                }
                
                // 点击选择按钮时触发文件输入
                document.getElementById('selectButton').addEventListener('click', function() {
                    document.getElementById('fileInput').click();
                });
                
                // 文件选择变化时显示所选文件/文件夹名称
                document.getElementById('fileInput').addEventListener('change', function() {
                    const files = this.files;
                    const selectedName = document.getElementById('selectedName');
                    const fileTypeRadio = document.querySelector('input[name="uploadType"][value="file"]');
                    
                    if (files.length === 0) {
                        selectedName.textContent = '未选择任何文件或文件夹';
                        return;
                    }
                    
                    if (fileTypeRadio.checked) {
                        // 文件模式
                        if (files.length === 1) {
                            selectedName.textContent = `已选择文件：${files[0].name}`;
                        } else {
                            selectedName.textContent = `已选择 ${files.length} 个文件`;
                        }
                    } else {
                        // 文件夹模式
                        // 查找所有唯一的目录名
                        const directories = new Set();
                        for (let i = 0; i < files.length; i++) {
                            if (files[i].webkitRelativePath) {
                                const dir = files[i].webkitRelativePath.split('/')[0];
                                directories.add(dir);
                            }
                        }
                        
                        if (directories.size === 1) {
                            selectedName.textContent = `已选择文件夹：${directories.values().next().value}`;
                        } else if (directories.size > 1) {
                            selectedName.textContent = `已选择 ${directories.size} 个文件夹`;
                        } else if (files.length === 1) {
                            selectedName.textContent = `已选择文件夹：${files[0].name}`;
                        }
                    }
                });
                
                // 页面加载时初始化
                document.addEventListener('DOMContentLoaded', function() {
                    toggleUploadMode();
                });
                
                document.getElementById('uploadForm').addEventListener('submit', function(e) {
                    e.preventDefault();
                    
                    const formData = new FormData();
                    const files = document.getElementById('fileInput').files;
                    const acl = document.querySelector('select[name="acl"]').value;
                    
                    if (files.length === 0) {
                        alert('请选择要上传的文件');
                        return;
                    }
                    
                    // 显示进度容器
                    document.getElementById('progressContainer').style.display = 'block';
                    const progressList = document.getElementById('progressList');
                    progressList.innerHTML = '';
                    
                    // 为每个文件创建上传任务
                    const uploadPromises = Array.from(files).map(file => {
                        const uploadId = Date.now() + '_' + Math.random();
                        
                        // 获取文件的完整相对路径（对于文件夹上传）
                        let displayPath = file.name;
                        if (file.webkitRelativePath) {
                            displayPath = file.webkitRelativePath;
                        }
                        
                        // 创建进度项
                        const progressItem = document.createElement('div');
                        progressItem.className = 'progress-item';
                        progressItem.id = 'progress-' + uploadId;
                        progressItem.innerHTML = `
                            <div class="progress-text">${displayPath} - 准备上传...</div>
                            <div class="progress-bar">
                                <div class="progress-fill" style="width: 0%"></div>
                            </div>
                        `;
                        progressList.appendChild(progressItem);
                        
                        // 创建文件专用的FormData
                        const fileFormData = new FormData();
                        fileFormData.append('file', file);
                        fileFormData.append('acl', acl);
                        fileFormData.append('upload_id', uploadId);
                        
                        // 如果是文件夹上传，发送完整路径信息
                        if (file.webkitRelativePath) {
                            fileFormData.append('relative_path', file.webkitRelativePath);
                        }
                        
                        // 构建上传URL
                        let uploadUrl = '/upload/';
                        if ('{{ folder_path }}') {
                            uploadUrl = '/upload/' + '{{ folder_path }}';
                        }
                        
                        // 发送文件
                        return fetch(uploadUrl, {
                            method: 'POST',
                            body: fileFormData
                        }).then(response => response.json())
                        .then(data => {
                            if (data.status === 'error') {
                                throw new Error(data.message);
                            }
                            // 更新进度为完成
                            const progressFill = progressItem.querySelector('.progress-fill');
                            const progressText = progressItem.querySelector('.progress-text');
                            progressFill.style.width = '100%';
                            progressText.textContent = file.name + ' - 上传完成';
                        })
                        .catch(error => {
                            // 更新为错误状态
                            const progressFill = progressItem.querySelector('.progress-fill');
                            const progressText = progressItem.querySelector('.progress-text');
                            progressFill.style.backgroundColor = '#f44336';
                            progressText.textContent = file.name + ' - 上传失败: ' + error.message;
                        });
                    });
                    
                    // 等待所有上传完成
                    Promise.all(uploadPromises).then(() => {
                        setTimeout(() => {
                            location.reload();
                        }, 2000);
                    });
                });
                
                // 轮询获取上传进度
                function checkProgress() {
                    const uploadIds = Array.from(document.querySelectorAll('.progress-item'))
                        .map(item => item.id.replace('progress-', ''));
                    
                    if (uploadIds.length === 0) {
                        setTimeout(checkProgress, 1000);
                        return;
                    }
                    
                    fetch('/progress/' + uploadIds.join(','))
                        .then(response => response.json())
                        .then(data => {
                            data.forEach(item => {
                                const progressItem = document.getElementById('progress-' + item.upload_id);
                                if (progressItem && item.status === 'uploading') {
                                    const progressFill = progressItem.querySelector('.progress-fill');
                                    const progressText = progressItem.querySelector('.progress-text');
                                    progressFill.style.width = item.progress + '%';
                                    progressText.textContent = item.filename + ' - ' + 
                                        Math.round(item.progress) + '% (' + 
                                        (item.bytes_transferred / 1024 / 1024).toFixed(2) + ' MB)';
                                }
                            });
                        })
                        .finally(() => {
                            setTimeout(checkProgress, 500);
                        });
                }
                
                checkProgress();
            
                // 显示重命名弹窗
                function showRenameModal(key, name, isFolder) {
                    document.getElementById('oldKey').value = key;
                    document.getElementById('newName').value = name;
                    document.getElementById('isFolder').value = isFolder;
                    document.getElementById('renameModal').style.display = 'block';
                }
                
                // 关闭重命名弹窗
                function closeRenameModal() {
                    document.getElementById('renameModal').style.display = 'none';
                }
                
                // 提交重命名请求
                function submitRename() {
                    const oldKey = document.getElementById('oldKey').value;
                    const newName = document.getElementById('newName').value.trim();
                    const isFolder = document.getElementById('isFolder').value === 'true';
                    
                    if (!newName) {
                        alert('请输入新名称');
                        return;
                    }
                    
                    // 发送重命名请求
                    fetch('/rename/' + encodeURIComponent(oldKey), {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json'
                        },
                        body: JSON.stringify({
                            new_name: newName,
                            is_folder: isFolder
                        })
                    })
                    .then(response => response.json())
                    .then(data => {
                        if (data.status === 'success') {
                            alert('重命名成功');
                            location.reload();
                        } else {
                            alert('重命名失败: ' + data.message);
                        }
                    })
                    .catch(error => {
                        alert('重命名失败: ' + error.message);
                    });
                }
            
                // 文件夹删除确认
                function confirmDeleteFolder(folderKey, folderName) {
                    return confirm('⚠️  警告：确定要删除文件夹 "' + folderName + '" 吗？\n\n此操作将删除该文件夹及其所有子文件，且不可恢复！');
                }
                
                // 显示URL弹窗
                function showUrl(url) {
                    document.getElementById('urlDisplay').value = url;
                    document.getElementById('urlModal').style.display = 'block';
                }
                
                // 关闭弹窗
                function closeUrlModal() {
                    document.getElementById('urlModal').style.display = 'none';
                }
                
                // 点击复制URL
                function copyUrl() {
                    const urlDisplay = document.getElementById('urlDisplay');
                    urlDisplay.select();
                    document.execCommand('copy');
                    alert('URL已复制到剪贴板');
                }
                
                // 点击模态框外部关闭
                window.onclick = function(event) {
                    const modal = document.getElementById('urlModal');
                    if (event.target === modal) {
                        modal.style.display = 'none';
                    }
                }
                
                checkProgress();
            </script>
            
            <!-- URL显示模态框 -->
            <div id="urlModal" class="modal">
                <div class="modal-content">
                    <span class="close" onclick="closeUrlModal()">&times;</span>
                    <h3>文件URL</h3>
                    <input type="text" id="urlDisplay" class="url-display" readonly>
                    <button class="btn btn-upload" onclick="copyUrl()">复制URL</button>
                </div>
            </div>
            
            <!-- 重命名模态框 -->
            <div id="renameModal" class="modal">
                <div class="modal-content">
                    <span class="close" onclick="closeRenameModal()">&times;</span>
                    <h3>重命名</h3>
                    <input type="text" id="newName" class="url-display" placeholder="请输入新名称">
                    <input type="hidden" id="oldKey">
                    <input type="hidden" id="isFolder">
                    <div style="margin-top: 15px;">
                        <button class="btn btn-upload" onclick="submitRename()">确认</button>
                        <button class="btn btn-delete" onclick="closeRenameModal()">取消</button>
                    </div>
                </div>
            </div>
        </body>
        </html>
        ''', 
            bucket_name=current_bucket,
            acl_options=ACL_OPTIONS,
            file_nodes=file_nodes,
            breadcrumb=breadcrumb,
            folder_path=folder_path,
            error_msg=error_msg,
            get_s3_url=get_s3_url,
            get_file_icon=get_file_icon,
            favicon_data=favicon_data,
            all_buckets=all_buckets
        )
    else:
        # POST请求由新的upload_file路由处理
        return redirect(url_for('index', folder_path=folder_path))

@app.route('/upload/', methods=['POST'])
@app.route('/upload/<path:folder_path>', methods=['POST'])
def upload_file(folder_path=''):
    # 添加更详细的调试日志
    print("\n=== 收到文件上传请求 ===")
    print(f"upload_file被调用，folder_path: {folder_path}")
    print(f"请求表单数据: {dict(request.form)}")
    print(f"请求文件列表: {list(request.files.keys())}")
    
    # 获取单个文件（与前端代码匹配，每个请求只上传一个文件）
    file = request.files.get('file')
    acl = request.form.get('acl', 'public-read')
    upload_id = request.form.get('upload_id')
    
    print(f"[SUCCESS] 收到的文件名: {file.filename if file else 'None'}")
    print(f"[SUCCESS] ACL权限: {acl}")
    print(f"[SUCCESS] Upload ID: {upload_id}")
    
    if not file or file.filename == '':
        print("[ERROR] 没有选择文件，返回错误")
        return jsonify({'status': 'error', 'message': '没有选择文件'})
    
    results = []
    
    # 构建上传路径（保持原始文件名，不使用secure_filename）
    # 如果是文件夹上传，使用相对路径
    relative_path = request.form.get('relative_path')
    print(f"[DEBUG] 相对路径: {relative_path}")
    
    # 获取指定的存储桶
    bucket_name = request.form.get('bucket')
    print(f"[DEBUG] 请求的存储桶: {bucket_name}")
    
    # 如果没有指定存储桶，使用当前存储桶
    if not bucket_name:
        bucket_name = get_current_bucket()
        print(f"[DEBUG] 使用当前存储桶: {bucket_name}")
    else:
        print(f"[DEBUG] 使用指定存储桶: {bucket_name}")
    
    # 验证存储桶是否在允许的列表中
    if bucket_name not in S3_BUCKETS:
        print(f"[ERROR] 存储桶 {bucket_name} 不在允许列表中")
        return jsonify({'status': 'error', 'message': f'存储桶 {bucket_name} 不在允许列表中'})
    
    # 存储桶信息
    print(f"[DEBUG] 当前使用的存储桶: {bucket_name}")
    print(f"[DEBUG] 可用存储桶列表: {S3_BUCKETS}")
    
    # 处理上传路径
    if relative_path:
        # 文件夹上传，使用完整的相对路径结构
        # 注意：当用户上传文件夹时，浏览器会发送webkitRelativePath，包含了完整的相对路径
        # 我们需要保留这个相对路径结构，以便正确还原文件夹结构
        upload_key = relative_path
        
        # 如果当前在子目录中，添加子目录路径
        if folder_path:
            upload_key = folder_path.rstrip('/') + '/' + relative_path
            print(f"[DEBUG] 在子目录中，添加路径前缀: {folder_path}")
    else:
        # 单个文件上传
        if folder_path:
            upload_key = folder_path.rstrip('/') + '/' + file.filename
            print(f"[DEBUG] 在子目录中，添加路径前缀: {folder_path}")
        else:
            upload_key = file.filename
    
    print(f"[DEBUG] 上传文件: {file.filename} -> {upload_key}")
    print(f"[SECURITY] 存储桶: {bucket_name}, 权限: {acl}")
    
    try:
        # 获取文件大小
        file.seek(0, os.SEEK_END)
        file_size = file.tell()
        file.seek(0)
        
        print(f"[DEBUG] 文件大小: {file_size} 字节 ({file_size / 1024 / 1024:.2f} MB)")
        
        # 创建进度回调
        callback = ProgressCallback(upload_id, file.filename)
        callback.file_size = file_size
        
        print(f"[SWITCH] 开始上传文件到S3存储桶 '{bucket_name}'...")
        
        # 确定文件的 MIME 类型
        content_type, _ = mimetypes.guess_type(file.filename)
        if content_type is None:
            content_type = 'application/octet-stream'
        
        # 上传文件到 S3 - 使用请求中指定的存储桶
        s3_client.upload_fileobj(
            file,
            bucket_name,  # 使用请求中指定的存储桶
            upload_key,
            ExtraArgs={'ACL': acl, 'ContentType': content_type},
            Callback=callback
        )
        
        print(f"[SUCCESS] 上传成功: {upload_key}")
        print(f"[SUCCESS] 文件成功保存到存储桶 '{bucket_name}'")
        
        # 标记上传完成
        upload_progress[upload_id] = {
            'filename': file.filename,
            'progress': 100,
            'bytes_transferred': file_size,
            'status': 'completed',
            'bucket': bucket_name
        }
        
        results.append({
            'filename': file.filename,
            'status': 'success',
            'key': upload_key,
            'bucket': bucket_name
        })
        
    except ClientError as e:
        print(f"[ERROR] ClientError 来自存储桶 '{bucket_name}': {e.response['Error']['Message']}")
        upload_progress[upload_id] = {
            'filename': file.filename,
            'progress': 0,
            'bytes_transferred': 0,
            'status': 'error',
            'error': e.response['Error']['Message'],
            'bucket': bucket_name
        }
        results.append({
            'filename': file.filename,
            'status': 'error',
            'message': e.response['Error']['Message'],
            'bucket': bucket_name
        })
    except Exception as e:
        print(f"[ERROR] 上传错误到存储桶 '{bucket_name}': {str(e)}")
        import traceback
        print(f"[ERROR] 错误详情: {traceback.format_exc()}")
        upload_progress[upload_id] = {
            'filename': file.filename,
            'progress': 0,
            'bytes_transferred': 0,
            'status': 'error',
            'error': str(e),
            'bucket': bucket_name
        }
        results.append({
            'filename': file.filename,
            'status': 'error',
            'message': str(e),
            'bucket': bucket_name
        })
    
    print(f"[DEBUG] 上传结果: {results}")
    return jsonify({'status': 'success', 'results': results, 'bucket': bucket_name})

@app.route('/progress/<upload_ids>')
def get_progress(upload_ids):
    ids = upload_ids.split(',')
    progress_data = []
    
    for upload_id in ids:
        if upload_id in upload_progress:
            progress_data.append({
                'upload_id': upload_id,
                **upload_progress[upload_id]
            })
        else:
            progress_data.append({
                'upload_id': upload_id,
                'filename': 'Unknown',
                'progress': 0,
                'bytes_transferred': 0,
                'status': 'not_found'
            })
    
    return jsonify(progress_data)

# 下载 S3 文件
@app.route('/download/<path:filename>')
def download_file(filename):
    try:
        # 从 S3 读取文件到内存
        response = s3_client.get_object(Bucket=get_current_bucket(), Key=filename)
        file_data = io.BytesIO(response['Body'].read())
        
        # 响应下载请求
        return send_file(
            file_data,
            as_attachment=True,
            download_name=os.path.basename(filename),
            mimetype=response.get('ContentType', 'application/octet-stream')
        )
    except ClientError as e:
        return f"下载失败：{e.response['Error']['Message']}", 500

# 删除 S3 文件或文件夹
@app.route('/delete/<path:filename>')
def delete_file(filename):
    try:
        # 检查是否是文件夹（以斜杠结尾）
        is_folder = filename.endswith('/')
        
        if is_folder:
            # 文件夹删除：删除所有子文件
            print(f"[DELETE]  删除文件夹: {filename}")
            
            # 列出文件夹下的所有文件
            response = s3_client.list_objects_v2(Bucket=get_current_bucket(), Prefix=filename)
            
            if 'Contents' in response:
                # 统计文件数量
                file_count = len(response['Contents'])
                print(f"[DEBUG] 找到 {file_count} 个文件需要删除")
                
                # 批量删除所有文件
                for obj in response['Contents']:
                    s3_client.delete_object(Bucket=get_current_bucket(), Key=obj['Key'])
                
                print(f"[SUCCESS] 文件夹删除成功，已删除 {file_count} 个文件")
            else:
                print(f"[DEBUG] 文件夹为空，直接删除目录标记")
            
            # 还需要删除文件夹标记（如果有的话）
            try:
                s3_client.delete_object(Bucket=get_current_bucket(), Key=filename)
            except:
                pass  # 如果没有文件夹标记也没关系
        
        else:
            # 普通文件删除
            print(f"[DELETE]  删除文件: {filename}")
            s3_client.delete_object(Bucket=get_current_bucket(), Key=filename)
            print(f"[SUCCESS] 文件删除成功")
        
        # 获取文件/文件夹所在目录路径，用于返回上级目录
        if '/' in filename:
            if is_folder:
                # 如果是文件夹，获取其父目录
                folder_path = filename.rstrip('/')
                if '/' in folder_path:
                    folder_path = folder_path.rsplit('/', 1)[0] + '/'
                else:
                    folder_path = ''
            else:
                # 如果是文件，获取其所在目录
                folder_path = filename.rsplit('/', 1)[0] + '/'
        else:
            folder_path = ''
        
        return redirect(url_for('index', folder_path=folder_path))
    
    except ClientError as e:
        error_msg = f"删除失败：{e.response['Error']['Message']}"
        print(f"[ERROR] {error_msg}")
        return error_msg, 500

# 重命名 S3 文件或文件夹
@app.route('/rename/<path:old_key>', methods=['POST'])
def rename_file(old_key):
    try:
        data = request.get_json()
        new_name = data.get('new_name', '')
        is_folder = data.get('is_folder', False)
        
        # 验证新名称
        if not new_name:
            return jsonify({'status': 'error', 'message': '新名称不能为空'})
        
        # 安全检查：防止路径遍历攻击
        if '..' in new_name or new_name.startswith('/'):
            return jsonify({'status': 'error', 'message': '新名称包含非法字符'})
        
        # 构建新的key
        if is_folder:
            # 文件夹重命名
            # 获取父目录路径
            parent_path = ''
            if '/' in old_key.rstrip('/'):
                parent_path = old_key.rstrip('/').rsplit('/', 1)[0] + '/'
            
            new_key = parent_path + new_name + '/'
            
            # 列出所有子文件
            response = s3_client.list_objects_v2(Bucket=get_current_bucket(), Prefix=old_key)
            
            if 'Contents' in response:
                # 复制所有子文件到新路径
                for obj in response['Contents']:
                    old_file_key = obj['Key']
                    # 构建新文件路径
                    relative_path = old_file_key[len(old_key):]
                    new_file_key = new_key + relative_path
                    
                    # 获取原文件的ACL权限
                    try:
                        acl_response = s3_client.get_object_acl(Bucket=get_current_bucket(), Key=old_file_key)
                        # 提取Canned ACL（简化处理：检查是否有AllUsers组的读权限）
                        acl = 'private'  # 默认私有
                        for grant in acl_response.get('Grants', []):
                            if grant.get('Grantee', {}).get('URI') == 'http://acs.amazonaws.com/groups/global/AllUsers':
                                if grant.get('Permission') == 'READ':
                                    acl = 'public-read'
                                    break
                        
                        print(f"[DEBUG] 保留文件权限: {old_file_key} -> {acl}")
                    except Exception as e:
                        print(f"[WARNING]  获取ACL失败，使用默认权限: {str(e)}")
                        acl = 'private'
                    
                    # 复制文件并保留ACL权限
                    current_bucket = get_current_bucket()
                    copy_params = {
                        'Bucket': current_bucket,
                        'CopySource': {'Bucket': current_bucket, 'Key': old_file_key},
                        'Key': new_file_key
                    }
                    # 如果ACL不是默认的private，则添加ACL参数
                    if acl != 'private':
                        copy_params['ACL'] = acl
                    
                    s3_client.copy_object(**copy_params)
                
                # 删除旧文件
                for obj in response['Contents']:
                    s3_client.delete_object(Bucket=get_current_bucket(), Key=obj['Key'])
            
            print(f"[SUCCESS] 文件夹重命名成功: {old_key} -> {new_key}")
        else:
            # 文件重命名
            # 获取父目录路径
            parent_path = ''
            if '/' in old_key:
                parent_path = old_key.rsplit('/', 1)[0] + '/'
            
            new_key = parent_path + new_name
            
            # 获取原文件的ACL权限
            try:
                acl_response = s3_client.get_object_acl(Bucket=get_current_bucket(), Key=old_key)
                # 提取Canned ACL（简化处理：检查是否有AllUsers组的读权限）
                acl = 'private'  # 默认私有
                for grant in acl_response.get('Grants', []):
                    if grant.get('Grantee', {}).get('URI') == 'http://acs.amazonaws.com/groups/global/AllUsers':
                        if grant.get('Permission') == 'READ':
                            acl = 'public-read'
                            break
                
                print(f"[DEBUG] 保留文件权限: {old_key} -> {acl}")
            except Exception as e:
                print(f"[WARNING]  获取ACL失败，使用默认权限: {str(e)}")
                acl = 'private'
            
            # 复制文件到新key并保留ACL权限
            current_bucket = get_current_bucket()
            copy_params = {
                'Bucket': current_bucket,
                'CopySource': {'Bucket': current_bucket, 'Key': old_key},
                'Key': new_key
            }
            # 如果ACL不是默认的private，则添加ACL参数
            if acl != 'private':
                copy_params['ACL'] = acl
            
            s3_client.copy_object(**copy_params)
            
            # 删除旧文件
            s3_client.delete_object(Bucket=get_current_bucket(), Key=old_key)
            
            print(f"[SUCCESS] 文件重命名成功: {old_key} -> {new_key}")
        
        return jsonify({'status': 'success', 'message': '重命名成功'})
    
    except ClientError as e:
        print(f"[ERROR] 重命名失败: {e.response['Error']['Message']}")
        return jsonify({'status': 'error', 'message': e.response['Error']['Message']})
    except Exception as e:
        print(f"[ERROR] 重命名失败: {str(e)}")
        return jsonify({'status': 'error', 'message': str(e)})

# 运行应用
if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)