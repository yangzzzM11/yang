import json
import os
from datetime import datetime
from django.http import HttpRequest, HttpResponse, FileResponse, HttpResponseForbidden, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.core.paginator import Paginator
from django.contrib import messages
from django.utils.encoding import escape_uri_path
from urllib.parse import quote, unquote
import requests

# -------------------------- 全局配置（集中管理，便于维护） --------------------------
# 从环境变量获取OpenStack配置，默认值作为降级方案
OPENSTACK_CONFIG = {
    "auth_url": os.environ.get('OPENSTACK_AUTH_URL', 'http://192.168.25.225:5000/v3'),
    "swift_url": os.environ.get('OPENSTACK_SWIFT_URL', 'http://192.168.25.225:8080/v1'),
    "project_name": os.environ.get('OPENSTACK_PROJECT_NAME', 'admin'),
    "project_domain": os.environ.get('OPENSTACK_PROJECT_DOMAIN', 'default'),
    "user_domain": os.environ.get('OPENSTACK_USER_DOMAIN', 'default'),
    "account_id": os.environ.get('OPENSTACK_ACCOUNT_ID', 'AUTH_48c9371328994e70a545741195647c19')
}


# -------------------------- 基础视图（登录相关） --------------------------
def index(request: HttpRequest):
    """渲染登录页面"""
    # 若已登录，直接跳转容器列表页（优化用户体验）
    if 'token' in request.session:
        return redirect('/containers')
    return render(request, 'index.html')


def ensure_token_in_session(request):
    """确保 session 中存在有效的 OpenStack token。若存在则返回 True。
    支持通过环境变量 `OPENSTACK_ADMIN_TOKEN` 回退为管理员 token。"""
    token = request.session.get('token')
    if token:
        return True
    admin_token = os.environ.get('OPENSTACK_ADMIN_TOKEN')
    if admin_token:
        request.session['token'] = admin_token
        request.session['token_body'] = None
        request.session['user'] = os.environ.get('OPENSTACK_ADMIN_USER', 'admin')
        request.session['is_admin_token'] = True
        return True
    return False


def get_token(username: str, password: str) -> str | None:
    """
    调用OpenStack认证接口，获取用户Token
    :param username: 用户名
    :param password: 密码
    :return: 有效Token或None（认证失败）
    """
    auth_payload = {
        "auth": {
            "identity": {
                "methods": ["password"],
                "password": {
                    "user": {
                        "domain": {"name": OPENSTACK_CONFIG["user_domain"]},
                        "name": username,
                        "password": password
                    }
                }
            },
            "scope": {
                "project": {
                    "domain": {"name": OPENSTACK_CONFIG["project_domain"]},
                    "name": OPENSTACK_CONFIG["project_name"]
                }
            }
        }
    }

    try:
        response = requests.post(
            url=f"{OPENSTACK_CONFIG['auth_url']}/auth/tokens",
            json=auth_payload,
            timeout=10,
            headers={"Content-Type": "application/json"}  # 显式指定请求头，避免兼容性问题
        )
        response.raise_for_status()  # 触发HTTP错误（如4xx/5xx）的异常
        return response.headers.get("X-Subject-Token")
    except requests.exceptions.RequestException:
        # 捕获所有请求异常（超时、连接失败、HTTP错误），不暴露具体细节
        return None


def login(request: HttpRequest):
    """处理用户登录请求（仅接受POST方法）"""
    # 非POST请求直接返回登录页
    if request.method != "POST":
        return render(request, 'index.html')

    # 获取表单数据（增加默认值，避免None值异常）
    username = request.POST.get("u", "").strip()
    password = request.POST.get("p", "").strip()

    # 基础表单校验（空值拦截，减少无效API调用）
    if not username or not password:
        return render(request, "index.html", {
            'login_error_msg': "用户名或密码不能为空"
        })

    # 调用认证接口
    token = get_token(username, password)
    if token:
        # 登录成功：存储用户信息到Session
        request.session['user'] = username
        request.session['token'] = token
        request.session.set_expiry(3600)  # 设置Session过期时间（1小时，增强安全性）
        return redirect('/containers')
    else:
        # 登录失败：返回错误提示
        return render(request, "index.html", {
            'login_error_msg': "用户名或密码不正确，请重新登录"
        })


# -------------------------- 容器相关视图 --------------------------
def containers(request: HttpRequest):
    """获取并展示容器列表（带分页）"""
    # 未登录拦截：跳转登录页
    if 'token' not in request.session:
        return redirect('/')

    # 基础参数准备
    token = request.session['token']
    headers = {"X-Auth-Token": token}
    account_api_url = f"{OPENSTACK_CONFIG['swift_url']}/{OPENSTACK_CONFIG['account_id']}"

    # 1. Token有效性校验（HEAD请求轻量校验，减少资源消耗）
    try:
        account_resp = requests.head(url=account_api_url, headers=headers, timeout=8)
        if account_resp.status_code == 401:
            # Token过期：清除Session并重定向登录
            request.session.flush()
            return render(request, 'containers.html', {'error_msg': "认证已过期，请重新登录"})
        elif account_resp.status_code not in [200, 204]:
            return render(request, 'containers.html', {'error_msg': "无法访问存储服务"})
    except requests.exceptions.RequestException:
        return render(request, 'containers.html', {'error_msg': "连接存储服务失败"})

    # 2. 获取容器列表（带JSON格式返回）
    try:
        containers_resp = requests.get(
            url=f"{account_api_url}?format=json",
            headers=headers,
            timeout=10
        )
        containers_resp.raise_for_status()  # 触发HTTP错误异常
        containers_data = containers_resp.json() if containers_resp.text else []
    except requests.exceptions.RequestException:
        return render(request, 'containers.html', {'error_msg': "获取容器列表失败"})
    except json.JSONDecodeError:
        return render(request, 'containers.html', {'error_msg': "解析容器数据失败"})

    # 3. 补充容器创建时间（遍历容器，调用HEAD接口获取详情）
    for container in containers_data:
        container_name = container.get('name', '')
        if not container_name:
            container['create_time'] = '未知'
            continue

        container_detail_url = f"{account_api_url}/{container_name}"
        try:
            detail_resp = requests.head(url=container_detail_url, headers=headers, timeout=5)
            timestamp = detail_resp.headers.get('X-Timestamp', '')
            if timestamp:
                try:
                    container['create_time'] = datetime.fromtimestamp(
                        float(timestamp)
                    ).strftime('%Y-%m-%d %H:%M:%S')
                except (ValueError, TypeError):
                    container['create_time'] = '格式异常'
            else:
                container['create_time'] = '未知'
        except requests.exceptions.RequestException:
            container['create_time'] = '获取失败'

    # 4. 分页处理（每页7条数据）
    paginator = Paginator(containers_data, 7)
    page_num = request.GET.get('page', 1)  # 默认为第1页
    page_obj = paginator.get_page(page_num)  # 自动处理无效页码（如负数、超出范围）

    # 5. 渲染容器列表页
    return render(request, 'containers.html', {'resp1': page_obj})


def objects(request: HttpRequest, data2: str):
    """查看指定容器内的所有对象（需容器名参数）"""
    # 1. 未登录拦截
    if 'token' not in request.session:
        return redirect('/')

    # 2. 基础参数准备
    token = request.session['token']
    headers = {"X-Auth-Token": token}
    objects_api_url = f"{OPENSTACK_CONFIG['swift_url']}/{OPENSTACK_CONFIG['account_id']}/{data2}?format=json"

    # 3. 调用API获取对象列表
    try:
        objects_resp = requests.get(url=objects_api_url, headers=headers, timeout=10)
        # Token过期处理
        if objects_resp.status_code == 401:
            request.session.flush()
            return render(request, 'container_objects.html', {
                'container_name': data2,
                'error_msg': "认证已过期，请重新登录"
            })
        # 其他错误状态码处理
        elif objects_resp.status_code != 200:
            return render(request, 'container_objects.html', {
                'container_name': data2,
                'error_msg': f"获取对象失败（状态码：{objects_resp.status_code}）"
            })

        # 解析对象数据（空响应处理）
        objects_data = objects_resp.json() if objects_resp.text else []
    except requests.exceptions.RequestException:
        return render(request, 'container_objects.html', {
            'container_name': data2,
            'error_msg': "连接存储服务失败"
        })
    except json.JSONDecodeError:
        return render(request, 'container_objects.html', {
            'container_name': data2,
            'error_msg': "解析对象数据失败"
        })

    # 4. 补充对象格式化时间（优化显示）
    for obj in objects_data:
        last_modified = obj.get('last_modified', '')
        if last_modified:
            try:
                obj['last_modified_cn'] = datetime.strptime(
                    last_modified, '%Y-%m-%dT%H:%M:%SZ'
                ).strftime('%Y-%m-%d %H:%M:%S')
            except (ValueError, TypeError):
                obj['last_modified_cn'] = '格式异常'
        else:
            obj['last_modified_cn'] = '未知'

    # 5. 渲染对象列表页
    return render(request, 'container_objects.html', {
        'container_name': data2,
        'objects': objects_data,
        'error_msg': None
    })

# 文件分类辅助函数
def get_file_category(file_name, content_type):
    """根据文件名和内容类型判断文件分类"""
    ext = file_name.split('.')[-1].lower() if '.' in file_name else ''
    content_type = content_type.lower() if content_type else ''
    
    # 图片
    image_exts = ['jpg', 'jpeg', 'png', 'gif', 'bmp', 'svg', 'webp', 'ico', 'tiff']
    if ext in image_exts or 'image' in content_type:
        return 'image'
    
    # 视频
    video_exts = ['mp4', 'avi', 'mov', 'mkv', 'wmv', 'flv', 'webm', 'm4v']
    if ext in video_exts or 'video' in content_type:
        return 'video'
    
    # 音频
    audio_exts = ['mp3', 'wav', 'flac', 'aac', 'ogg', 'm4a', 'wma']
    if ext in audio_exts or 'audio' in content_type:
        return 'audio'
    
    # 文档
    doc_exts = ['pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'txt', 'rtf', 'odt', 'ods', 'odp']
    if ext in doc_exts or 'document' in content_type or 'pdf' in content_type or 'msword' in content_type or 'spreadsheet' in content_type or 'presentation' in content_type:
        return 'document'
    
    # 压缩包
    archive_exts = ['zip', 'rar', '7z', 'tar', 'gz', 'bz2', 'xz', 'tar.gz']
    if ext in archive_exts or 'zip' in content_type or 'rar' in content_type or 'compressed' in content_type:
        return 'archive'
    
    # 代码文件
    code_exts = ['js', 'html', 'htm', 'css', 'py', 'java', 'cpp', 'c', 'php', 'rb', 'go', 'rs', 'swift', 'kt', 'ts', 'jsx', 'vue', 'json', 'xml', 'yaml', 'yml']
    if ext in code_exts or 'text' in content_type or 'javascript' in content_type or 'html' in content_type:
        return 'code'
    
    return 'other'

# 进入容器读取对象
def objects(request, data2):
    if not ensure_token_in_session(request):
        messages.info(request, '未检测到有效的 OpenStack token，且未配置管理员凭据；无法访问容器。')
        return redirect('/index')
    
    headers = {
        "X-Auth-Token": request.session['token']
    }
    
    # 对容器名进行 URL 编码
    encoded_container = quote(data2, safe='')
    url4 = f"http://192.168.25.225:8080/v1/AUTH_48c9371328994e70a545741195647c19/{encoded_container}?format=json"
    
    try:
        resp3 = requests.get(url4, headers=headers)
        
        if resp3.status_code != 200:
            error_msg = f"获取容器内容失败: HTTP {resp3.status_code}"
            return render(request, 'error.html', {'error_msg': error_msg})
        
        resp4 = resp3.json()
        
    except requests.exceptions.RequestException as e:
        error_msg = f"网络请求错误: {str(e)}"
        return render(request, 'error.html', {'error_msg': error_msg})
        
    except json.JSONDecodeError as e:
        error_msg = f"解析响应数据失败: {str(e)}"
        return render(request, 'error.html', {'error_msg': error_msg})
    
    # 处理文件分类和搜索
    category_filter = request.GET.get('category', 'all')  # 分类筛选
    search_query = request.GET.get('search', '').strip()  # 搜索关键词
    
    # 为每个文件添加分类信息
    for obj in resp4:
        if isinstance(obj, dict):
            file_name = obj.get('name', '')
            content_type = obj.get('content_type', '')
            obj['category'] = get_file_category(file_name, content_type)
    
    # 应用分类筛选
    if category_filter != 'all':
        resp4 = [obj for obj in resp4 if isinstance(obj, dict) and obj.get('category') == category_filter]
    
    # 应用搜索筛选
    if search_query:
        resp4 = [obj for obj in resp4 if isinstance(obj, dict) and search_query.lower() in obj.get('name', '').lower()]
    
    # 统计信息
    all_files = resp3.json() if resp3.status_code == 200 else []
    category_stats = {
        'all': len(all_files),
        'image': len([f for f in all_files if isinstance(f, dict) and get_file_category(f.get('name', ''), f.get('content_type', '')) == 'image']),
        'video': len([f for f in all_files if isinstance(f, dict) and get_file_category(f.get('name', ''), f.get('content_type', '')) == 'video']),
        'audio': len([f for f in all_files if isinstance(f, dict) and get_file_category(f.get('name', ''), f.get('content_type', '')) == 'audio']),
        'document': len([f for f in all_files if isinstance(f, dict) and get_file_category(f.get('name', ''), f.get('content_type', '')) == 'document']),
        'archive': len([f for f in all_files if isinstance(f, dict) and get_file_category(f.get('name', ''), f.get('content_type', '')) == 'archive']),
        'code': len([f for f in all_files if isinstance(f, dict) and get_file_category(f.get('name', ''), f.get('content_type', '')) == 'code']),
        'other': len([f for f in all_files if isinstance(f, dict) and get_file_category(f.get('name', ''), f.get('content_type', '')) == 'other']),
    }
    
    # 计算总大小
    total_size = sum(int(f.get('bytes', 0)) for f in all_files if isinstance(f, dict))
    
    pages = Paginator(resp4, 5)  # 每页显示5个文件
    page_number = request.GET.get('page', 1)
    page = pages.get_page(page_number)
    
    # 添加缓存控制头，确保页面总是获取最新数据
    response = render(request, 'objects.html', {
        'resp1': page, 
        'data2': data2,
        'category_filter': category_filter,
        'search_query': search_query,
        'category_stats': category_stats,
        'total_size': total_size,
        'total_files': len(all_files)
    })
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response['Pragma'] = 'no-cache'
    response['Expires'] = '0'
    return response

# 新增：文件删除功能
def delete_file(request, container_name, object_name):
    # 检查登录状态
    if not ensure_token_in_session(request):
        messages.info(request, '未检测到有效的 OpenStack token，且未配置管理员凭据；无法执行该操作。')
        return redirect('/index')
    
    # 只允许POST请求（更安全）
    if request.method != 'POST':
        return HttpResponseForbidden("仅支持POST请求")
    
    headers = {
        "X-Auth-Token": request.session['token']
    }
    
    # 构建删除URL，对容器名和对象名进行 URL 编码
    encoded_container = quote(container_name, safe='')
    encoded_object = quote(object_name, safe='')
    delete_url = f"http://192.168.25.225:8080/v1/AUTH_48c9371328994e70a545741195647c19/{encoded_container}/{encoded_object}"
    
    try:
        # 发送删除请求
        response = requests.delete(delete_url, headers=headers)
        
        if response.status_code == 204:  # Swift删除成功的状态码是204
            messages.success(request, f"文件 '{object_name}' 已成功删除")
        else:
            messages.error(request, f"删除失败: HTTP {response.status_code}")
            
    except requests.exceptions.RequestException as e:
        messages.error(request, f"删除请求错误: {str(e)}")
    
    # 删除后返回容器文件列表页面，添加时间戳强制刷新
    from time import time
    redirect_url = f'/objects/{container_name}/?t={int(time())}'
    response = redirect(redirect_url)
    # 添加缓存控制头，确保页面刷新
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response['Pragma'] = 'no-cache'
    response['Expires'] = '0'
    return response

# 文件重命名功能
def rename_file(request, container_name, object_name):
    if not ensure_token_in_session(request):
        messages.info(request, '未检测到有效的 OpenStack token，且未配置管理员凭据；无法执行该操作。')
        return redirect('/index')
    
    # 只允许POST请求
    if request.method != 'POST':
        return HttpResponseForbidden("仅支持POST请求")
    
    new_name = request.POST.get('new_name', '').strip()
    if not new_name:
        messages.error(request, "新文件名不能为空")
        from time import time
        redirect_url = f'/objects/{container_name}/?t={int(time())}'
        response = redirect(redirect_url)
        response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response['Pragma'] = 'no-cache'
        response['Expires'] = '0'
        return response
    
    # 验证新文件名（不能包含特殊字符，Swift 限制）
    if '/' in new_name or new_name.startswith('.'):
        messages.error(request, "文件名不能包含 '/' 或不能以 '.' 开头")
        from time import time
        redirect_url = f'/objects/{container_name}/?t={int(time())}'
        response = redirect(redirect_url)
        response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response['Pragma'] = 'no-cache'
        response['Expires'] = '0'
        return response
    
    headers = {
        "X-Auth-Token": request.session['token']
    }
    
    # 对容器名和对象名进行 URL 编码
    encoded_container = quote(container_name, safe='')
    encoded_old_object = quote(object_name, safe='')
    encoded_new_object = quote(new_name, safe='')
    
    try:
        # 第一步：获取原对象的元数据
        old_object_url = f"http://192.168.25.225:8080/v1/AUTH_48c9371328994e70a545741195647c19/{encoded_container}/{encoded_old_object}"
        head_response = requests.head(old_object_url, headers=headers, timeout=10)
        
        if head_response.status_code != 200:
            messages.error(request, f"原文件不存在或无法访问: HTTP {head_response.status_code}")
            from time import time
            redirect_url = f'/objects/{container_name}/?t={int(time())}'
            response = redirect(redirect_url)
            response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
            response['Pragma'] = 'no-cache'
            response['Expires'] = '0'
            return response
        
        # 获取原对象的 Content-Type
        content_type = head_response.headers.get('Content-Type', 'application/octet-stream')
        
        # 第二步：使用 COPY 操作创建新对象（Swift 通过 PUT + X-Copy-From 实现）
        new_object_url = f"http://192.168.25.225:8080/v1/AUTH_48c9371328994e70a545741195647c19/{encoded_container}/{encoded_new_object}"
        copy_headers = headers.copy()
        copy_headers['X-Copy-From'] = f'/{container_name}/{object_name}'
        copy_headers['Content-Type'] = content_type
        
        copy_response = requests.put(new_object_url, headers=copy_headers, timeout=30)
        
        if copy_response.status_code not in [201, 202]:
            # 如果新名称已存在，返回错误
            if copy_response.status_code == 409:
                messages.error(request, f"重命名失败：文件名 '{new_name}' 已存在")
            else:
                messages.error(request, f"重命名失败: HTTP {copy_response.status_code}")
            from time import time
            redirect_url = f'/objects/{container_name}/?t={int(time())}'
            response = redirect(redirect_url)
            response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
            response['Pragma'] = 'no-cache'
            response['Expires'] = '0'
            return response
        
        # 第三步：删除旧对象
        delete_response = requests.delete(old_object_url, headers=headers, timeout=10)
        
        if delete_response.status_code == 204:
            messages.success(request, f"文件已成功重命名为 '{new_name}'")
        else:
            # 如果删除失败，尝试删除新创建的对象
            requests.delete(new_object_url, headers=headers, timeout=5)
            messages.error(request, f"重命名失败：无法删除原文件 (HTTP {delete_response.status_code})")
            
    except requests.exceptions.RequestException as e:
        messages.error(request, f"重命名请求错误: {str(e)}")
    except Exception as e:
        messages.error(request, f"重命名时发生错误: {str(e)}")
    
    # 重命名后返回容器文件列表页面，添加时间戳强制刷新
    from time import time
    redirect_url = f'/objects/{container_name}/?t={int(time())}'
    response = redirect(redirect_url)
    # 添加缓存控制头，确保页面刷新
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response['Pragma'] = 'no-cache'
    response['Expires'] = '0'
    return response

# 文件下载功能
def download(request, container_name, object_name):
    if not ensure_token_in_session(request):
        messages.info(request, '未检测到有效的 OpenStack token，且未配置管理员凭据；无法执行该操作。')
        return redirect('/index')
    
    headers = {
        "X-Auth-Token": request.session['token']
    }
    
    # 对容器名和对象名进行 URL 编码
    encoded_container = quote(container_name, safe='')
    encoded_object = quote(object_name, safe='')
    download_url = f"http://192.168.25.225:8080/v1/AUTH_48c9371328994e70a545741195647c19/{encoded_container}/{encoded_object}"
    
    try:
        response = requests.get(download_url, headers=headers, stream=True)
        
        if response.status_code == 200:
            file_response = HttpResponse(
                response.content,
                content_type=response.headers.get('content-type', 'application/octet-stream')
            )
            
            filename = escape_uri_path(object_name)
            file_response['Content-Disposition'] = f'attachment; filename="{filename}"'
            file_response['Content-Length'] = response.headers.get('content-length', len(response.content))
            
            return file_response
        else:
            error_msg = f"下载失败: HTTP {response.status_code}"
            return render(request, 'error.html', {'error_msg': error_msg})
            
    except requests.exceptions.RequestException as e:
        error_msg = f"下载请求错误: {str(e)}"
        return render(request, 'error.html', {'error_msg': error_msg})

# 文件上传功能
def upload(request, container_name):
    if not ensure_token_in_session(request):
        messages.info(request, '未检测到有效的 OpenStack token，且未配置管理员凭据；无法执行该操作。')
        return redirect('/index')
    
    if request.method == 'POST' and request.FILES.get('myfile'):
        uploaded_file = request.FILES['myfile']
        headers = {
            "X-Auth-Token": request.session['token'],
            "Content-Type": uploaded_file.content_type
        }
        
        # 对容器名和文件名进行 URL 编码
        encoded_container = quote(container_name, safe='')
        encoded_filename = quote(uploaded_file.name, safe='')
        upload_url = f"http://192.168.25.225:8080/v1/AUTH_48c9371328994e70a545741195647c19/{encoded_container}/{encoded_filename}"
        
        try:
            response = requests.put(
                upload_url,
                data=uploaded_file.read(),
                headers=headers
            )
            
            if response.status_code in [201, 202]:
                messages.success(request, f"文件 '{uploaded_file.name}' 上传成功")  # 新增：上传成功提示
                # 添加时间戳参数强制刷新页面，避免缓存问题
                from time import time
                redirect_url = f'/objects/{container_name}/?t={int(time())}'
                response = redirect(redirect_url)
                # 添加缓存控制头，确保页面刷新
                response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
                response['Pragma'] = 'no-cache'
                response['Expires'] = '0'
                return response
            else:
                error_msg = f"上传失败: HTTP {response.status_code}"
                return render(request, 'error.html', {'error_msg': error_msg})
                
        except requests.exceptions.RequestException as e:
            error_msg = f"上传请求错误: {str(e)}"
            return render(request, 'error.html', {'error_msg': error_msg})
    
    # 添加时间戳参数强制刷新页面，避免缓存问题
    from time import time
    redirect_url = f'/objects/{container_name}/?t={int(time())}'
    response = redirect(redirect_url)
    # 添加缓存控制头，确保页面刷新
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response['Pragma'] = 'no-cache'
    response['Expires'] = '0'
    return response
# 创建容器功能
def create_container(request: HttpRequest):
    if not ensure_token_in_session(request):
        messages.info(request, '未检测到有效的 OpenStack token，且未配置管理员凭据；无法执行该操作。')
        return redirect('/index')
    
    if request.method == 'POST':
        container_name = request.POST.get('container_name')
        if not container_name:
            # 如果是 AJAX 请求，返回 JSON
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Content-Type') == 'application/x-www-form-urlencoded':
                return HttpResponse(json.dumps({'success': False, 'msg': '容器名称不能为空'}), content_type='application/json')
            return HttpResponseBadRequest("容器名称不能为空")
        
        headers = {
            "X-Auth-Token": request.session['token']
        }
        
        create_url = f"http://192.168.25.225:8080/v1/AUTH_48c9371328994e70a545741195647c19/{container_name}"
        
        try:
            response = requests.put(create_url, headers=headers)
            if response.status_code == 201:
                # 如果是 AJAX 请求，返回 JSON
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Content-Type') == 'application/x-www-form-urlencoded':
                    return HttpResponse(json.dumps({'success': True, 'msg': f"容器 '{container_name}' 创建成功"}), content_type='application/json')
                messages.success(request, f"容器 '{container_name}' 创建成功")
                return redirect('/containers')
            else:
                error_msg = f"创建失败: HTTP {response.status_code}"
                # 如果是 AJAX 请求，返回 JSON
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Content-Type') == 'application/x-www-form-urlencoded':
                    return HttpResponse(json.dumps({'success': False, 'msg': error_msg}), content_type='application/json')
                messages.error(request, error_msg)
                return render(request, 'create_container.html', {'container_name': container_name})
        except requests.exceptions.RequestException as e:
            error_msg = f"创建请求错误: {str(e)}"
            # 如果是 AJAX 请求，返回 JSON
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Content-Type') == 'application/x-www-form-urlencoded':
                return HttpResponse(json.dumps({'success': False, 'msg': error_msg}), content_type='application/json')
            messages.error(request, error_msg)
            return render(request, 'create_container.html', {'container_name': container_name})
    
    # GET 请求返回创建容器的表单页面
    return render(request, 'create_container.html')

# 删除容器功能（支持删除非空容器）
def delete_container(request, container_name):
    if not ensure_token_in_session(request):
        messages.info(request, '未检测到有效的 OpenStack token，且未配置管理员凭据；无法执行该操作。')
        return redirect('/index')
    
    # 只允许POST请求（更安全）
    if request.method != 'POST':
        return HttpResponseForbidden("仅支持POST请求")
    
    headers = {
        "X-Auth-Token": request.session['token']
    }
    
    # 对容器名进行 URL 编码
    encoded_container = quote(container_name, safe='')
    
    try:
        # 第一步：获取容器内所有对象（分页获取，确保获取所有对象）
        deleted_objects = 0
        failed_objects = []
        objects_url = f"http://192.168.25.225:8080/v1/AUTH_48c9371328994e70a545741195647c19/{encoded_container}?format=json"
        
        # 获取所有对象（可能需要处理分页）
        all_objects = []
        page_marker = None
        
        while True:
            current_url = objects_url
            if page_marker:
                current_url += f"&marker={quote(page_marker, safe='')}"
            
            try:
                objects_response = requests.get(current_url, headers=headers, timeout=10)
                
                if objects_response.status_code == 200:
                    objects_list = objects_response.json()
                    if isinstance(objects_list, list):
                        all_objects.extend(objects_list)
                        # Swift 如果返回的对象数量少于请求的数量，说明没有更多了
                        if len(objects_list) < 1000:  # Swift 默认每页最多1000个对象
                            break
                        # 获取最后一个对象名作为下一页的标记
                        if len(objects_list) > 0:
                            page_marker = objects_list[-1].get('name')
                        else:
                            break
                    else:
                        break
                elif objects_response.status_code == 404:
                    # 容器不存在或为空
                    break
                else:
                    break
            except:
                break
        
        # 如果容器不为空，先删除所有对象
        if len(all_objects) > 0:
            for obj in all_objects:
                if isinstance(obj, dict) and 'name' in obj:
                    object_name = obj['name']
                    encoded_object = quote(object_name, safe='')
                    delete_object_url = f"http://192.168.25.225:8080/v1/AUTH_48c9371328994e70a545741195647c19/{encoded_container}/{encoded_object}"
                    
                    try:
                        delete_obj_response = requests.delete(delete_object_url, headers=headers, timeout=5)
                        if delete_obj_response.status_code == 204:
                            deleted_objects += 1
                        else:
                            failed_objects.append(object_name)
                    except requests.exceptions.RequestException:
                        failed_objects.append(object_name)
        
        # 如果有文件删除失败，且失败数量较多，提示用户
        if len(failed_objects) > 0 and len(failed_objects) == len(all_objects):
            messages.error(request, f"删除失败：无法删除容器 '{container_name}' 中的文件，容器删除已取消")
            from time import time
            redirect_url = f'/containers/?t={int(time())}'
            response = redirect(redirect_url)
            response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
            response['Pragma'] = 'no-cache'
            response['Expires'] = '0'
            return response
        
        # 第二步：删除容器本身
        container_url = f"http://192.168.25.225:8080/v1/AUTH_48c9371328994e70a545741195647c19/{encoded_container}"
        delete_response = requests.delete(container_url, headers=headers, timeout=10)
        
        if delete_response.status_code == 204:
            # 容器删除成功
            if deleted_objects > 0:
                messages.success(request, f"容器 '{container_name}' 及其中的 {deleted_objects} 个文件已成功删除")
            else:
                messages.success(request, f"容器 '{container_name}' 已成功删除")
            
            if failed_objects:
                messages.warning(request, f"警告：{len(failed_objects)} 个文件删除失败，但容器已删除")
        elif delete_response.status_code == 409:
            # 409 表示容器不为空（可能有些文件删除失败）
            if failed_objects:
                messages.error(request, f"删除失败：容器 '{container_name}' 中仍有 {len(failed_objects)} 个文件无法删除，请手动删除后再试")
            else:
                messages.error(request, f"删除失败：容器 '{container_name}' 不为空，请先删除所有文件")
        elif delete_response.status_code == 404:
            messages.error(request, f"删除失败：容器 '{container_name}' 不存在")
        else:
            messages.error(request, f"删除容器失败: HTTP {delete_response.status_code}")
            
    except requests.exceptions.RequestException as e:
        messages.error(request, f"删除请求错误: {str(e)}")
    except Exception as e:
        messages.error(request, f"删除容器时发生错误: {str(e)}")
    
    # 删除后返回容器列表页面，添加时间戳强制刷新
    from time import time
    redirect_url = f'/containers/?t={int(time())}'
    response = redirect(redirect_url)
    # 添加缓存控制头，确保页面刷新
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response['Pragma'] = 'no-cache'
    response['Expires'] = '0'
    return response

# 文件内容预览功能
def preview_file(request, container_name, object_name):
    """预览文件内容（文本、图片等）"""
    if not request.session.get('token'):
        messages.info(request, '未检测到有效的 OpenStack token，请先使用具有 OpenStack 访问权限的账号登录。')
        return redirect('/index')
    
    headers = {
        "X-Auth-Token": request.session['token']
    }
    
    # 对容器名和对象名进行 URL 编码
    encoded_container = quote(container_name, safe='')
    encoded_object = quote(object_name, safe='')
    file_url = f"http://192.168.25.225:8080/v1/AUTH_48c9371328994e70a545741195647c19/{encoded_container}/{encoded_object}"
    
    try:
        # 先获取文件元数据
        head_response = requests.head(file_url, headers=headers, timeout=10)
        
        if head_response.status_code != 200:
            return HttpResponse(f"无法访问文件: HTTP {head_response.status_code}", status=404)
        
        content_type = head_response.headers.get('Content-Type', '').lower()
        content_length = int(head_response.headers.get('Content-Length', 0))
        
        # 限制预览文件大小（最大 5MB）
        max_preview_size = 5 * 1024 * 1024  # 5MB
        if content_length > max_preview_size:
            return HttpResponse("文件太大，无法预览（最大 5MB）", status=413)
        
        # 获取文件内容
        get_response = requests.get(file_url, headers=headers, timeout=30, stream=True)
        
        if get_response.status_code != 200:
            return HttpResponse(f"无法获取文件内容: HTTP {get_response.status_code}", status=404)
        
        # 判断文件类型并返回相应内容
        file_ext = object_name.split('.')[-1].lower() if '.' in object_name else ''
        
        # 文本文件预览
        text_types = ['txt', 'md', 'log', 'json', 'xml', 'yaml', 'yml', 'ini', 'conf', 'cfg']
        text_content_types = ['text/', 'application/json', 'application/xml', 'application/x-yaml']
        
        if (file_ext in text_types or 
            any(ct in content_type for ct in text_content_types) or
            'javascript' in content_type or 'html' in content_type or 'css' in content_type):
            
            # 读取文本内容
            content = get_response.content.decode('utf-8', errors='ignore')
            
            # 限制显示行数（前1000行）
            lines = content.split('\n')
            if len(lines) > 1000:
                content = '\n'.join(lines[:1000]) + f'\n\n... (还有 {len(lines) - 1000} 行未显示)'
            
            return HttpResponse(content, content_type='text/plain; charset=utf-8')
        
        # 图片文件直接返回
        elif 'image' in content_type or file_ext in ['jpg', 'jpeg', 'png', 'gif', 'bmp', 'svg', 'webp']:
            return HttpResponse(get_response.content, content_type=content_type)
        
        # 其他类型返回提示
        else:
            return HttpResponse(f"不支持预览此文件类型: {content_type}\n文件大小: {content_length} 字节", 
                              content_type='text/plain; charset=utf-8')
    
    except requests.exceptions.RequestException as e:
        return HttpResponse(f"网络错误: {str(e)}", status=500)
    except Exception as e:
        return HttpResponse(f"预览错误: {str(e)}", status=500)

# 对象查看（详情）功能
def object_detail(request, container_name, object_name):
    if not request.session.get('token'):
        messages.info(request, '未检测到有效的 OpenStack token，请先使用具有 OpenStack 访问权限的账号登录。')
        return redirect('/index')
    
    headers = {
        "X-Auth-Token": request.session['token']
    }
    
    # 构建正确的详情 URL（Swift 获取对象元数据用 HEAD 请求）
    # 对容器名和对象名进行 URL 编码，确保特殊字符正确处理
    encoded_container = quote(container_name, safe='')
    encoded_object = quote(object_name, safe='')
    detail_url = f"http://192.168.25.225:8080/v1/AUTH_48c9371328994e70a545741195647c19/{encoded_container}/{encoded_object}"
    
    try:
        # 发送 HEAD 请求获取元数据（比 GET 更高效，不返回文件内容）
        response = requests.head(detail_url, headers=headers, timeout=10)
        
        if response.status_code == 404:
            messages.error(request, f"文件 '{object_name}' 不存在")
            return redirect(f'/objects/{container_name}/')
        
        if response.status_code != 200:
            messages.error(request, f"获取详情失败: HTTP {response.status_code}")
            return redirect(f'/objects/{container_name}/')
        
        # 提取元数据（兼容 Swift 可能返回的不同字段）
        content_type = response.headers.get('Content-Type', '未知')
        content_length = response.headers.get('Content-Length', '未知')
        last_modified = response.headers.get('Last-Modified', '未知')
        etag = response.headers.get('ETag', '未知')
        
        # 格式化文件大小
        file_size = '未知'
        if content_length != '未知' and content_length:
            try:
                size_bytes = int(content_length)
                if size_bytes < 1024:
                    file_size = f"{size_bytes} B"
                elif size_bytes < 1024 * 1024:
                    file_size = f"{size_bytes / 1024:.2f} KB"
                elif size_bytes < 1024 * 1024 * 1024:
                    file_size = f"{size_bytes / (1024 * 1024):.2f} MB"
                else:
                    file_size = f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"
            except:
                file_size = content_length
        
        # 格式化最后修改时间
        formatted_time = last_modified
        if last_modified != '未知' and last_modified:
            try:
                from datetime import datetime
                from email.utils import parsedate_to_datetime
                dt = parsedate_to_datetime(last_modified)
                formatted_time = dt.strftime('%Y-%m-%d %H:%M:%S')
            except:
                pass
        
        object_detail = {
            'name': object_name,
            'content_type': content_type,
            'content_length': content_length,
            'file_size': file_size,  # 格式化后的文件大小
            'last_modified': last_modified,
            'formatted_time': formatted_time,  # 格式化后的时间
            'etag': etag,
            'container_name': container_name
        }
        
        # 调试：打印数据，确认是否获取到
        print("获取到的对象详情：", object_detail)
        
        return render(request, 'object_detail.html', {
            'object_detail': object_detail,  # 确保键名和模板一致
            'container_name': container_name
        })
    
    except requests.exceptions.RequestException as e:
        messages.error(request, f"网络错误: {str(e)}")
        from time import time
        redirect_url = f'/objects/{container_name}/?t={int(time())}'
        response = redirect(redirect_url)
        response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response['Pragma'] = 'no-cache'
        response['Expires'] = '0'
        return response