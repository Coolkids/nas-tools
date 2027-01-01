"""客户端 API，使用独立的令牌和 API Key 鉴权。"""

from fastapi import Form, Query
from pydantic import Json
from web.http import Router, request

from app.rsschecker import RssChecker
from app.utils import TokenCache
from config import Config
from web.action import WebAction
from web.backend.user import User
from web.security import require_auth, login_required, generate_access_token

api = Router(max_body_size=16 * 1024**2)


def Failed():
    """
    返回失败结果
    """
    return {
        "code": -1,
        "success": False,
        "data": {}
    }


@api.post('/user/login', tags=['user'])
def user_login_post(
    field_username: str = Form(..., alias='username', description='用户名'),
    field_password: str = Form(..., alias='password', description='密码'),
):
    """
    用户登录
    """
    fields = {
        "username": field_username,
        "password": field_password,
    }
    args = fields
    username = args.get('username')
    password = args.get('password')
    if not username or not password:
        return {"code": 1, "success": False, "message": "用户名或密码错误"}
    user_info = User().get_user(username)
    if not user_info:
        return {"code": 1, "success": False, "message": "用户名或密码错误"}
    # 校验密码
    if not user_info.verify_password(password):
        return {"code": 1, "success": False, "message": "用户名或密码错误"}
    # 缓存Token
    token = generate_access_token(username)
    TokenCache.set(token, token)
    return {
        "code": 0,
        "success": True,
        "data": {
            "token": token,
            "apikey": Config().get_config("security").get("api_key"),
            "userinfo": {
                "userid": user_info.id,
                "username": user_info.username,
                "userpris": str(user_info.pris).split(",")
            }
        }
    }


@api.post('/user/info', tags=['user'])
@login_required
def user_info_post(
    field_username: str = Form(..., alias='username', description='用户名'),
):
    """
    获取用户信息
    """
    fields = {
        "username": field_username,
    }
    args = fields
    username = args.get('username')
    user_info = User().get_user(username)
    if not user_info:
        return {"code": 1, "success": False, "message": "用户名不正确"}
    return {
        "code": 0,
        "success": True,
        "data": {
            "userid": user_info.id,
            "username": user_info.username,
            "userpris": str(user_info.pris).split(",")
        }
    }


@api.post('/user/manage', tags=['user'])
@login_required
def user_manage_post(
    field_oper: str = Form(..., alias='oper', description='操作类型（add 新增/del删除）'),
    field_name: str = Form(..., alias='name', description='用户名'),
    field_password: str | None = Form(None, alias='password', description='密码（新增用户时必填）'),
    field_pris: str | None = Form(None, alias='pris', description='权限'),
):
    """
    用户管理
    """
    fields = {
        "oper": field_oper,
        "name": field_name,
        "password": field_password,
        "pris": field_pris,
    }
    return WebAction().api_action(cmd='user_manager', data=fields)


@api.post('/user/list', tags=['user'])
@login_required
def user_list_post():
    """
    查询所有用户
    """
    return WebAction().api_action(cmd='get_users')


@api.get('/service/mediainfo', tags=['service'])
@require_auth
def service_media_info_get(
    field_name: str = Query(..., alias='name', description='名称'),
):
    """
    识别媒体信息（密钥认证）
    """
    fields = {
        "name": field_name,
    }
    return WebAction().api_action(cmd='name_test', data=fields)


@api.post('/service/name/test', tags=['service'])
@login_required
def service_name_test_post(
    field_name: str = Form(..., alias='name', description='名称'),
):
    """
    名称识别测试
    """
    fields = {
        "name": field_name,
    }
    return WebAction().api_action(cmd='name_test', data=fields)


@api.post('/service/rule/test', tags=['service'])
@login_required
def service_rule_test_post(
    field_title: str = Form(..., alias='title', description='名称'),
    field_subtitle: str | None = Form(None, alias='subtitle', description='描述'),
    field_size: float | None = Form(None, alias='size', description='大小（GB）'),
):
    """
    过滤规则测试
    """
    fields = {
        "title": field_title,
        "subtitle": field_subtitle,
        "size": field_size,
    }
    return WebAction().api_action(cmd='rule_test', data=fields)


@api.post('/service/network/test', tags=['service'])
@login_required
def service_network_test_post():
    """
    检测后端内置目标的网络连接性，不接受自定义 URL
    """
    return WebAction().api_action(cmd='net_test')


@api.post('/service/run', tags=['service'])
@login_required
def service_run_post(
    field_item: str = Form(..., alias='item', description='服务名称（autoremovetorrents、pttransfer、sync、douban、subscribe_search_all）'),
):
    """
    运行服务
    """
    fields = {
        "item": field_item,
    }
    return WebAction().api_action(cmd='sch', data=fields)


@api.post('/indexer/list', tags=['indexer'])
@login_required
def indexer_list_post():
    """
    查询索引器列表
    """
    return WebAction().api_action(cmd='get_indexers')


@api.post('/search/keyword', tags=['search'])
@login_required
def search_keyword_post(
    field_search_word: str = Form(..., alias='search_word', description='搜索关键字'),
    field_unident: int | None = Form(None, alias='unident', description='快速模式（0-否/1-是）'),
    field_filters: str | None = Form(None, alias='filters', description='过滤条件'),
    field_tmdbid: str | None = Form(None, alias='tmdbid', description='TMDBID'),
    field_media_type: str | None = Form(None, alias='media_type', description='类型（电影/电视剧）'),
):
    """
    根据关键字/TMDBID搜索
    """
    fields = {
        "search_word": field_search_word,
        "unident": field_unident,
        "filters": field_filters,
        "tmdbid": field_tmdbid,
        "media_type": field_media_type,
    }
    return WebAction().api_action(cmd='search', data=fields)


@api.post('/search/result', tags=['search'])
@login_required
def search_result_post():
    """
    查询搜索结果
    """
    return WebAction().api_action(cmd='get_search_result')


@api.post('/download/search', tags=['download'])
@login_required
def download_search_post(
    field_id: int = Form(..., alias='id', description='搜索结果ID'),
    field_dir: str | None = Form(None, alias='dir', description='保存目录'),
    field_setting: str | None = Form(None, alias='setting', description='下载设置'),
):
    """
    下载搜索结果
    """
    fields = {
        "id": field_id,
        "dir": field_dir,
        "setting": field_setting,
    }
    return WebAction().api_action(cmd='download', data=fields)


@api.post('/download/item', tags=['download'])
@login_required
def download_item_post(
    field_enclosure: str = Form(..., alias='enclosure', description='链接URL'),
    field_title: str = Form(..., alias='title', description='标题'),
    field_site: str | None = Form(None, alias='site', description='站点名称'),
    field_description: str | None = Form(None, alias='description', description='描述'),
    field_page_url: str | None = Form(None, alias='page_url', description='详情页面URL'),
    field_size: str | None = Form(None, alias='size', description='大小'),
    field_seeders: str | None = Form(None, alias='seeders', description='做种数'),
    field_dl_dir: str | None = Form(None, alias='dl_dir', description='保存目录'),
):
    """
    下载链接
    """
    fields = {
        "enclosure": field_enclosure,
        "title": field_title,
        "site": field_site,
        "description": field_description,
        "page_url": field_page_url,
        "size": field_size,
        "seeders": field_seeders,
        "dl_dir": field_dl_dir,
    }
    return WebAction().api_action(cmd='download_link', data=fields)


@api.post('/download/start', tags=['download'])
@login_required
def download_start_post(
    field_id: str = Form(..., alias='id', description='任务ID'),
):
    """
    开始下载任务
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='pt_start', data=fields)


@api.post('/download/stop', tags=['download'])
@login_required
def download_stop_post(
    field_id: str = Form(..., alias='id', description='任务ID'),
):
    """
    暂停下载任务
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='pt_stop', data=fields)


@api.post('/download/info', tags=['download'])
@login_required
def download_info_post(
    field_ids: str = Form(..., alias='ids', description='任务IDS'),
):
    """
    查询下载进度
    """
    fields = {
        "ids": field_ids,
    }
    return WebAction().api_action(cmd='pt_info', data=fields)


@api.post('/download/remove', tags=['download'])
@login_required
def download_remove_post(
    field_id: str = Form(..., alias='id', description='任务ID'),
):
    """
    删除下载任务
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='pt_remove', data=fields)


@api.post('/download/history', tags=['download'])
@login_required
def download_history_post(
    field_page: str = Form(..., alias='page', description='第几页'),
):
    """
    查询下载历史
    """
    fields = {
        "page": field_page,
    }
    return WebAction().api_action(cmd='get_downloaded', data=fields)


@api.post('/download/now', tags=['download'])
@login_required
def download_now_post():
    """
    查询正在下载的任务
    """
    return WebAction().api_action(cmd='get_downloading')


@api.post('/download/config/info', tags=['download'])
@login_required
def download_config_info_post(
    field_sid: str = Form(..., alias='sid', description='下载设置ID'),
):
    """
    查询下载设置
    """
    fields = {
        "sid": field_sid,
    }
    return WebAction().api_action(cmd='get_download_setting', data=fields)


@api.post('/download/config/update', tags=['download'])
@login_required
def download_config_update_post(
    field_sid: str | None = Form(None, alias='sid', description='下载设置ID（留空时新增）'),
    field_name: str = Form(..., alias='name', description='名称'),
    field_category: str | None = Form(None, alias='category', description='分类'),
    field_tags: str | None = Form(None, alias='tags', description='标签'),
    field_content_layout: int | None = Form(None, alias='content_layout', description='布局（0-全局/1-原始/2-创建子文件夹/3-不建子文件夹）'),
    field_is_paused: int | None = Form(None, alias='is_paused', description='动作（0-添加后开始/1-添加后暂停）'),
    field_upload_limit: int | None = Form(None, alias='upload_limit', description='上传速度限制'),
    field_download_limit: int | None = Form(None, alias='download_limit', description='下载速度限制'),
    field_ratio_limit: int | None = Form(None, alias='ratio_limit', description='分享率限制'),
    field_seeding_time_limit: int | None = Form(None, alias='seeding_time_limit', description='做种时间限制'),
    field_downloader: str | None = Form(None, alias='downloader', description='下载器（Qbittorrent/Transmission/115网盘/Aria2）'),
):
    """
    新增/修改下载设置
    """
    fields = {
        "sid": field_sid,
        "name": field_name,
        "category": field_category,
        "tags": field_tags,
        "content_layout": field_content_layout,
        "is_paused": field_is_paused,
        "upload_limit": field_upload_limit,
        "download_limit": field_download_limit,
        "ratio_limit": field_ratio_limit,
        "seeding_time_limit": field_seeding_time_limit,
        "downloader": field_downloader,
    }
    return WebAction().api_action(cmd='update_download_setting', data=fields)


@api.post('/download/config/delete', tags=['download'])
@login_required
def download_config_delete_post(
    field_sid: str = Form(..., alias='sid', description='下载设置ID'),
):
    """
    删除下载设置
    """
    fields = {
        "sid": field_sid,
    }
    return WebAction().api_action(cmd='delete_download_setting', data=fields)


@api.post('/download/config/list', tags=['download'])
@login_required
def download_config_list_post(
    field_sid: str | None = Form(None, alias='sid', description='ID'),
):
    """
    查询下载设置
    """
    fields = {
        "sid": field_sid,
    }
    return WebAction().api_action(cmd="get_download_setting", data=fields)


@api.post('/download/config/directory', tags=['download'])
@login_required
def download_config_directory_post(
    field_sid: str | None = Form(None, alias='sid', description='下载设置ID'),
):
    """
    查询下载保存目录
    """
    fields = {
        "sid": field_sid,
    }
    return WebAction().api_action(cmd="get_download_dirs", data=fields)


@api.post('/organization/unknown/delete', tags=['organization'])
@login_required
def unknown_delete_post(
    field_id: str = Form(..., alias='id', description='未识别记录ID'),
):
    """
    删除未识别记录
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='del_unknown_path', data=fields)


@api.post('/organization/unknown/rename', tags=['organization'])
@login_required
def unknown_rename_post(
    field_logid: str | None = Form(None, alias='logid', description='转移历史记录ID'),
    field_unknown_id: str | None = Form(None, alias='unknown_id', description='未识别记录ID'),
    field_syncmod: str = Form(..., alias='syncmod', description='转移模式'),
    field_tmdb: int | None = Form(None, alias='tmdb', description='TMDB ID'),
    field_title: str | None = Form(None, alias='title', description='标题'),
    field_year: str | None = Form(None, alias='year', description='年份'),
    field_type: str | None = Form(None, alias='type', description='类型（MOV/TV/ANIME）'),
    field_season: int | None = Form(None, alias='season', description='季号'),
    field_episode_format: str | None = Form(None, alias='episode_format', description='集数定位'),
    field_min_filesize: int | None = Form(None, alias='min_filesize', description='最小文件大小'),
):
    """
    手动识别
    """
    fields = {
        "logid": field_logid,
        "unknown_id": field_unknown_id,
        "syncmod": field_syncmod,
        "tmdb": field_tmdb,
        "title": field_title,
        "year": field_year,
        "type": field_type,
        "season": field_season,
        "episode_format": field_episode_format,
        "min_filesize": field_min_filesize,
    }
    return WebAction().api_action(cmd='rename', data=fields)


@api.post('/organization/unknown/renameudf', tags=['organization'])
@login_required
def unknown_renameudf_post(
    field_inpath: str = Form(..., alias='inpath', description='源目录'),
    field_outpath: str = Form(..., alias='outpath', description='目的目录'),
    field_syncmod: str = Form(..., alias='syncmod', description='转移模式'),
    field_tmdb: int | None = Form(None, alias='tmdb', description='TMDB ID'),
    field_title: str | None = Form(None, alias='title', description='标题'),
    field_year: str | None = Form(None, alias='year', description='年份'),
    field_type: str | None = Form(None, alias='type', description='类型（MOV/TV/ANIME）'),
    field_season: int | None = Form(None, alias='season', description='季号'),
    field_episode_format: str | None = Form(None, alias='episode_format', description='集数定位'),
    field_episode_details: str | None = Form(None, alias='episode_details', description='集数范围'),
    field_episode_offset: str | None = Form(None, alias='episode_offset', description='集数偏移'),
    field_min_filesize: int | None = Form(None, alias='min_filesize', description='最小文件大小'),
):
    """
    自定义识别
    """
    fields = {
        "inpath": field_inpath,
        "outpath": field_outpath,
        "syncmod": field_syncmod,
        "tmdb": field_tmdb,
        "title": field_title,
        "year": field_year,
        "type": field_type,
        "season": field_season,
        "episode_format": field_episode_format,
        "episode_details": field_episode_details,
        "episode_offset": field_episode_offset,
        "min_filesize": field_min_filesize,
    }
    return WebAction().api_action(cmd='rename_udf', data=fields)


@api.post('/organization/unknown/redo', tags=['organization'])
@login_required
def unknown_redo_post(
    field_flag: str = Form(..., alias='flag', description='类型（unknow/history）'),
    field_ids: list[str] = Form(..., alias='ids', description='记录ID'),
):
    """
    重新识别
    """
    fields = {
        "flag": field_flag,
        "ids": field_ids,
    }
    return WebAction().api_action(cmd='re_identification', data=fields)


@api.post('/organization/history/delete', tags=['organization'])
@login_required
def transfer_history_delete_post(
    field_logids: list[str] = Form(..., alias='logids', description='记录IDS'),
):
    """
    删除媒体整理历史记录
    """
    fields = {
        "logids": field_logids,
    }
    return WebAction().api_action(cmd='delete_history', data=fields)


@api.post('/organization/unknown/list', tags=['organization'])
@login_required
def transfer_unknown_list_post():
    """
    查询所有未识别记录
    """
    return WebAction().api_action(cmd='get_unknown_list')


@api.post('/organization/history/list', tags=['organization'])
@login_required
def transfer_history_list_post(
    field_page: int = Form(..., alias='page', description='页码'),
    field_pagenum: int = Form(..., alias='pagenum', description='每页条数'),
    field_keyword: str | None = Form(None, alias='keyword', description='过滤关键字'),
):
    """
    查询媒体整理历史记录
    """
    fields = {
        "page": field_page,
        "pagenum": field_pagenum,
        "keyword": field_keyword,
    }
    return WebAction().api_action(cmd='get_transfer_history', data=fields)


@api.post('/organization/history/restore', tags=['organization'])
@login_required
def transfer_history_restore_post(
    field_logid: int = Form(..., alias='logid', description='记录ID'),
):
    """
    还原move类型转移的文件
    """
    fields = {
        "logid": field_logid,
    }
    return WebAction().api_action(cmd='restore_transfer_history', data=fields)


@api.post('/organization/history/statistics', tags=['organization'])
@login_required
def history_statistics_post():
    """
    查询转移历史统计数据
    """
    return WebAction().api_action(cmd='get_transfer_statistics')


@api.post('/organization/cache/empty', tags=['organization'])
@login_required
def transfer_cache_empty_post():
    """
    清空文件转移缓存
    """
    return WebAction().api_action(cmd='truncate_blacklist')


@api.post('/library/sync/start', tags=['library'])
@login_required
def library_sync_start_post():
    """
    开始媒体库同步
    """
    return WebAction().api_action(cmd='start_mediasync')


@api.post('/library/sync/status', tags=['library'])
@login_required
def library_sync_status_post():
    """
    查询媒体库同步状态
    """
    return WebAction().api_action(cmd='mediasync_state')


@api.post('/library/mediaserver/playhistory', tags=['library'])
@login_required
def library_play_history_post():
    """
    查询媒体库播放历史
    """
    return WebAction().api_action(cmd='get_library_playhistory')


@api.post('/library/mediaserver/statistics', tags=['library'])
@login_required
def library_statistics_post():
    """
    查询媒体库统计数据
    """
    return WebAction().api_action(cmd="get_library_mediacount")


@api.post('/library/space', tags=['library'])
@login_required
def library_space_post():
    """
    查询媒体库存储空间
    """
    return WebAction().api_action(cmd='get_library_spacesize')


@api.post('/system/logging', tags=['system'])
@login_required
def system_logging_post(
    field_refresh_new: int = Form(..., alias='refresh_new', description='是否刷新增量日志（0-否/1-是）'),
):
    """
    获取实时日志
    """
    fields = {
        "refresh_new": field_refresh_new,
    }
    return WebAction().api_action(cmd='logging', data=fields)


@api.post('/system/version', tags=['system'])
@login_required
def system_version_post():
    """
    查询最新版本号
    """
    return WebAction().api_action(cmd='version')


@api.post('/system/path', tags=['system'])
@login_required
def system_path_post(
    field_dir: str = Form(..., alias='dir', description='路径'),
    field_filter: str = Form(..., alias='filter', description='过滤器（ONLYFILE/ONLYDIR/MEDIAFILE/SUBFILE/ALL）'),
):
    """
    查询目录的子目录/文件
    """
    fields = {
        "dir": field_dir,
        "filter": field_filter,
    }
    return WebAction().api_action(cmd='get_sub_path', data=fields)


@api.post('/system/update', tags=['system'])
@login_required
def system_update_post():
    """
    升级
    """
    return WebAction().api_action(cmd='update_system')


@api.post('/system/logout', tags=['system'])
@login_required
def system_logout_post():
    """
    注销
    """
    token = request.headers.get("Authorization", "").split()[-1]
    if token:
        TokenCache.delete(token)
    return {
        "code": 0,
        "success": True
    }


@api.post('/system/message', tags=['system'])
@login_required
def system_message_post(
    field_lst_time: str | None = Form(None, alias='lst_time', description='时间（YYYY-MM-DD HH24:MI:SS）'),
):
    """
    查询消息中心消息
    """
    fields = {
        "lst_time": field_lst_time,
    }
    return WebAction().get_system_message(lst_time=fields.get("lst_time"))


@api.post('/system/progress', tags=['system'])
@login_required
def system_progress_post(
    field_type: str = Form(..., alias='type', description='类型（search/mediasync）'),
):
    """
    查询搜索/媒体同步等进度
    """
    fields = {
        "type": field_type,
    }
    return WebAction().api_action(cmd='refresh_process', data=fields)


@api.post('/config/update', tags=['config'])
@login_required
def config_update_post(
    field_items: Json[dict] = Form(..., alias='items', description='配置项'),
):
    """
    新增/修改配置
    """
    fields = {
        "items": field_items,
    }
    return WebAction().api_action(cmd='update_config', data=fields.get("items"))


@api.post('/config/test', tags=['config'])
@login_required
def config_test_post(
    field_command: str = Form(..., alias='command', description='测试命令'),
):
    """
    测试配置连通性
    """
    fields = {
        "command": field_command,
    }
    return WebAction().api_action(cmd='test_connection', data=fields)


@api.post('/config/restore', tags=['config'])
@login_required
def config_restore_post(
    field_file_name: str = Form(..., alias='file_name', description='备份文件名'),
):
    """
    恢复备份的配置
    """
    fields = {
        "file_name": field_file_name,
    }
    return WebAction().api_action(cmd='restory_backup', data=fields)


@api.post('/config/info', tags=['config'])
@login_required
def config_info_post():
    """
    获取所有配置信息
    """
    return {
        "code": 0,
        "success": True,
        "data": Config().get_config_for_api()
    }


@api.post('/config/directory', tags=['config'])
@login_required
def config_directory_post(
    field_oper: str = Form(..., alias='oper', description='操作类型（add/sub/set）'),
    field_key: str = Form(..., alias='key', description='配置项'),
    field_value: str = Form(..., alias='value', description='配置值'),
):
    """
    配置媒体库目录
    """
    fields = {
        "oper": field_oper,
        "key": field_key,
        "value": field_value,
    }
    return WebAction().api_action(cmd='update_directory', data=fields)


@api.post('/subscribe/delete', tags=['subscribe'])
@login_required
def subscribe_delete_post(
    field_name: str | None = Form(None, alias='name', description='名称'),
    field_type: str | None = Form(None, alias='type', description='类型（MOV/TV）'),
    field_year: str | None = Form(None, alias='year', description='发行年份'),
    field_season: int | None = Form(None, alias='season', description='季号'),
    field_rssid: int | None = Form(None, alias='rssid', description='已有订阅ID'),
    field_tmdbid: str | None = Form(None, alias='tmdbid', description='TMDBID'),
):
    """
    删除订阅
    """
    fields = {
        "name": field_name,
        "type": field_type,
        "year": field_year,
        "season": field_season,
        "rssid": field_rssid,
        "tmdbid": field_tmdbid,
    }
    return WebAction().api_action(cmd='remove_rss_media', data=fields)


@api.post('/subscribe/add', tags=['subscribe'])
@login_required
def subscribe_add_post(
    field_name: str = Form(..., alias='name', description='名称'),
    field_type: str = Form(..., alias='type', description='类型（MOV/TV）'),
    field_year: str | None = Form(None, alias='year', description='发行年份'),
    field_keyword: str | None = Form(None, alias='keyword', description='自定义搜索词'),
    field_season: int | None = Form(None, alias='season', description='季号'),
    field_rssid: int | None = Form(None, alias='rssid', description='已有订阅ID'),
    field_mediaid: str | None = Form(None, alias='mediaid', description='TMDBID/DB:豆瓣ID'),
    field_fuzzy_match: int | None = Form(None, alias='fuzzy_match', description='模糊匹配（0-否/1-是）'),
    field_search_sites: list[str] | None = Form(None, alias='search_sites', description='索引器'),
    field_over_edition: int | None = Form(None, alias='over_edition', description='洗版（0-否/1-是）'),
    field_filter_restype: str | None = Form(None, alias='filter_restype', description='资源类型'),
    field_filter_pix: str | None = Form(None, alias='filter_pix', description='分辨率'),
    field_filter_team: str | None = Form(None, alias='filter_team', description='字幕组/发布组'),
    field_filter_rule: int | None = Form(None, alias='filter_rule', description='过滤规则'),
    field_download_setting: int | None = Form(None, alias='download_setting', description='下载设置'),
    field_save_path: str | None = Form(None, alias='save_path', description='保存路径'),
    field_total_ep: int | None = Form(None, alias='total_ep', description='总集数'),
    field_current_ep: int | None = Form(None, alias='current_ep', description='开始集数'),
):
    """
    新增/修改订阅
    """
    fields = {
        "name": field_name,
        "type": field_type,
        "year": field_year,
        "keyword": field_keyword,
        "season": field_season,
        "rssid": field_rssid,
        "mediaid": field_mediaid,
        "fuzzy_match": field_fuzzy_match,
        "search_sites": field_search_sites,
        "over_edition": field_over_edition,
        "filter_restype": field_filter_restype,
        "filter_pix": field_filter_pix,
        "filter_team": field_filter_team,
        "filter_rule": field_filter_rule,
        "download_setting": field_download_setting,
        "save_path": field_save_path,
        "total_ep": field_total_ep,
        "current_ep": field_current_ep,
    }
    return WebAction().api_action(cmd='add_rss_media', data=fields)


@api.post('/subscribe/movie/date', tags=['subscribe'])
@login_required
def subscribe_movie_date_post(
    field_id: str = Form(..., alias='id', description='TMDBID/DB:豆瓣ID'),
):
    """
    电影上映日期
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='movie_calendar_data', data=fields)


@api.post('/subscribe/tv/date', tags=['subscribe'])
@login_required
def subscribetv_date_post(
    field_id: str = Form(..., alias='id', description='TMDBID/DB:豆瓣ID'),
    field_season: int = Form(..., alias='season', description='季号'),
    field_name: str | None = Form(None, alias='name', description='名称'),
):
    """
    电视剧上映日期
    """
    fields = {
        "id": field_id,
        "season": field_season,
        "name": field_name,
    }
    return WebAction().api_action(cmd='tv_calendar_data', data=fields)


@api.post('/subscribe/search', tags=['subscribe'])
@login_required
def subscribe_search_post(
    field_type: str = Form(..., alias='type', description='类型（MOV/TV）'),
    field_rssid: int = Form(..., alias='rssid', description='订阅ID'),
):
    """
    订阅刷新搜索
    """
    fields = {
        "type": field_type,
        "rssid": field_rssid,
    }
    return WebAction().api_action(cmd='refresh_rss', data=fields)


@api.post('/subscribe/info', tags=['subscribe'])
@login_required
def subscribe_info_post(
    field_rssid: int = Form(..., alias='rssid', description='订阅ID'),
    field_type: str = Form(..., alias='type', description='订阅类型（MOV/TV）'),
):
    """
    订阅详情
    """
    fields = {
        "rssid": field_rssid,
        "type": field_type,
    }
    return WebAction().api_action(cmd='rss_detail', data=fields)


@api.post('/subscribe/redo', tags=['subscribe'])
@login_required
def subscribe_redo_post(
    field_rssid: int = Form(..., alias='rssid', description='订阅历史ID'),
    field_type: str = Form(..., alias='type', description='订阅类型（MOV/TV）'),
):
    """
    历史重新订阅
    """
    fields = {
        "rssid": field_rssid,
        "type": field_type,
    }
    return WebAction().api_action(cmd='re_rss_history', data=fields)


@api.post('/subscribe/history/delete', tags=['subscribe'])
@login_required
def subscribe_history_delete_post(
    field_rssid: int = Form(..., alias='rssid', description='订阅ID'),
):
    """
    删除订阅历史
    """
    fields = {
        "rssid": field_rssid,
    }
    return WebAction().api_action(cmd='delete_rss_history', data=fields)


@api.post('/subscribe/history', tags=['subscribe'])
@login_required
def subscribe_history_post(
    field_type: str = Form(..., alias='type', description='类型（MOV/TV）'),
):
    """
    查询订阅历史
    """
    fields = {
        "type": field_type,
    }
    return WebAction().api_action(cmd='get_rss_history', data=fields)


@api.post('/subscribe/cache/delete', tags=['subscribe'])
@login_required
def subscribe_cache_delete_post():
    """
    清理订阅缓存
    """
    return WebAction().api_action(cmd='truncate_rsshistory')


@api.post('/subscribe/movie/list', tags=['subscribe'])
@login_required
def subscribe_movie_list_post():
    """
    查询所有电影订阅
    """
    return WebAction().api_action(cmd='get_movie_rss_list')


@api.post('/subscribe/tv/list', tags=['subscribe'])
@login_required
def subscribe_tv_list_post():
    """
    查询所有电视剧订阅
    """
    return WebAction().api_action(cmd='get_tv_rss_list')


@api.post('/recommend/list', tags=['recommend'])
@login_required
def recommend_list_post(
    field_type: str = Form(..., alias='type', description='媒体列表类型（MOV/TV/SEARCH/DOWNLOADED/TRENDING/DISCOVER/DOUBANTAG）'),
    field_subtype: str | None = Form(None, alias='subtype', description='具体推荐来源或查询模式'),
    field_page: int = Form(..., alias='page', description='页码'),
    field_tmdbid: str | None = Form(None, alias='tmdbid', description='TMDB ID（相似/推荐列表）'),
    field_personid: str | None = Form(None, alias='personid', description='人物 ID'),
    field_week: str | None = Form(None, alias='week', description='Bangumi 周序号'),
    field_keyword: str | None = Form(None, alias='keyword', description='搜索词'),
    field_source: str | None = Form(None, alias='source', description='搜索源'),
    field_params: Json | None = Form(None, alias='params', description='发现条件 JSON'),
):
    """
    推荐列表
    """
    fields = {
        "type": field_type,
        "subtype": field_subtype,
        "page": field_page,
        "tmdbid": field_tmdbid,
        "personid": field_personid,
        "week": field_week,
        "keyword": field_keyword,
        "source": field_source,
        "params": field_params,
    }
    return WebAction().api_action(cmd='get_recommend', data=fields)


@api.post('/rss/info', tags=['rss'])
@login_required
def rss_info_post(
    field_id: int = Form(..., alias='id', description='任务ID'),
):
    """
    自定义订阅任务详情
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='get_userrss_task', data=fields)


@api.post('/rss/delete', tags=['rss'])
@login_required
def rss_delete_post(
    field_id: int = Form(..., alias='id', description='任务ID'),
):
    """
    删除自定义订阅任务
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='delete_userrss_task', data=fields)


@api.post('/rss/update', tags=['rss'])
@login_required
def rss_update_post(
    field_id: int | None = Form(None, alias='id', description='任务ID'),
    field_name: str = Form(..., alias='name', description='任务名称'),
    field_address: str = Form(..., alias='address', description='RSS地址'),
    field_parser: int = Form(..., alias='parser', description='解析器ID'),
    field_interval: int = Form(..., alias='interval', description='刷新间隔（分钟）'),
    field_uses: str = Form(..., alias='uses', description='动作'),
    field_state: str = Form(..., alias='state', description='状态（Y/N）'),
    field_include: str | None = Form(None, alias='include', description='包含'),
    field_exclude: str | None = Form(None, alias='exclude', description='排除'),
    field_filterrule: int | None = Form(None, alias='filterrule', description='过滤规则'),
    field_note: str | None = Form(None, alias='note', description='备注'),
):
    """
    新增/修改自定义订阅任务
    """
    fields = {
        "id": field_id,
        "name": field_name,
        "address": field_address,
        "parser": field_parser,
        "interval": field_interval,
        "uses": field_uses,
        "state": field_state,
        "include": field_include,
        "exclude": field_exclude,
        "filterrule": field_filterrule,
        "note": field_note,
    }
    return WebAction().api_action(cmd='update_userrss_task', data=fields)


@api.post('/rss/parser/info', tags=['rss'])
@login_required
def rss_parser_info_post(
    field_id: int = Form(..., alias='id', description='解析器ID'),
):
    """
    解析器详情
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='get_rssparser', data=fields)


@api.post('/rss/parser/delete', tags=['rss'])
@login_required
def rss_parser_delete_post(
    field_id: int = Form(..., alias='id', description='解析器ID'),
):
    """
    删除解析器
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='delete_rssparser', data=fields)


@api.post('/rss/parser/update', tags=['rss'])
@login_required
def rss_parser_update_post(
    field_id: int = Form(..., alias='id', description='解析器ID'),
    field_name: str = Form(..., alias='name', description='名称'),
    field_type: str = Form(..., alias='type', description='类型（JSON/XML）'),
    field_format: str = Form(..., alias='format', description='解析格式'),
    field_params: str | None = Form(None, alias='params', description='附加参数'),
):
    """
    新增/修改解析器
    """
    fields = {
        "id": field_id,
        "name": field_name,
        "type": field_type,
        "format": field_format,
        "params": field_params,
    }
    return WebAction().api_action(cmd='update_rssparser', data=fields)


@api.post('/rss/parser/list', tags=['rss'])
@login_required
def rss_parser_list_post():
    """
    查询所有解析器
    """
    return {
        "code": 0,
        "success": True,
        "data": {
            "parsers": RssChecker().get_userrss_parser()
        }
    }


@api.post('/rss/list', tags=['rss'])
@login_required
def rss_list_post():
    """
    查询所有自定义订阅任务
    """
    return {
        "code": 0,
        "success": False,
        "data": {
            "tasks": RssChecker().get_rsstask_info(),
            "parsers": RssChecker().get_userrss_parser()
        }
    }


@api.post('/rss/preview', tags=['rss'])
@login_required
def rss_preview_post(
    field_id: int = Form(..., alias='id', description='任务ID'),
):
    """
    自定义订阅预览
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='list_rss_articles', data=fields)


@api.post('/rss/name/test', tags=['rss'])
@login_required
def rss_name_test_post(
    field_taskid: int = Form(..., alias='taskid', description='任务ID'),
    field_title: str = Form(..., alias='title', description='名称'),
):
    """
    自定义订阅名称测试
    """
    fields = {
        "taskid": field_taskid,
        "title": field_title,
    }
    return WebAction().api_action(cmd='rss_article_test', data=fields)


@api.post('/rss/item/history', tags=['rss'])
@login_required
def rss_item_history_post(
    field_id: int = Form(..., alias='id', description='任务ID'),
):
    """
    自定义订阅任务条目处理记录
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='list_rss_history', data=fields)


@api.post('/rss/item/set', tags=['rss'])
@login_required
def rss_item_set_post(
    field_flag: str = Form(..., alias='flag', description='操作类型（set_finished/set_unfinish）'),
    field_articles: list[Json] = Form(..., alias='articles', description='条目（JSON 条目）'),
):
    """
    自定义订阅任务条目状态调整
    """
    fields = {
        "flag": field_flag,
        "articles": field_articles,
    }
    return WebAction().api_action(cmd='rss_articles_check', data=fields)


@api.post('/rss/item/download', tags=['rss'])
@login_required
def rss_item_download_post(
    field_taskid: int = Form(..., alias='taskid', description='任务ID'),
    field_articles: list[Json] = Form(..., alias='articles', description='条目（JSON 条目）'),
):
    """
    自定义订阅任务条目下载
    """
    fields = {
        "taskid": field_taskid,
        "articles": field_articles,
    }
    return WebAction().api_action(cmd='rss_articles_download', data=fields)


@api.post('/media/search', tags=['media'])
@login_required
def media_search_post(
    field_keyword: str = Form(..., alias='keyword', description='关键字'),
    field_searchtype: str | None = Form(None, alias='searchtype', description='搜索源'),
):
    """
    搜索TMDB/豆瓣词条
    """
    fields = {
        "keyword": field_keyword,
        "searchtype": field_searchtype,
    }
    return WebAction().api_action(cmd='search_media_infos', data=fields)


@api.post('/media/cache/update', tags=['media'])
@login_required
def media_cache_update_post(
    field_key: str = Form(..., alias='key', description='缓存Key值'),
    field_title: str = Form(..., alias='title', description='标题'),
):
    """
    修改TMDB缓存标题
    """
    fields = {
        "key": field_key,
        "title": field_title,
    }
    return WebAction().api_action(cmd='modify_tmdb_cache', data=fields)


@api.post('/media/cache/delete', tags=['media'])
@login_required
def media_cache_delete_post(
    field_cache_key: str = Form(..., alias='cache_key', description='缓存Key值'),
):
    """
    删除TMDB缓存
    """
    fields = {
        "cache_key": field_cache_key,
    }
    return WebAction().api_action(cmd='delete_tmdb_cache', data=fields)


@api.post('/media/cache/clear', tags=['media'])
@login_required
def media_cache_clear_post():
    """
    清空TMDB缓存
    """
    return WebAction().api_action(cmd='clear_tmdb_cache')


@api.post('/media/tv/seasons', tags=['media'])
@login_required
def media_tv_seasons_post(
    field_tmdbid: str = Form(..., alias='tmdbid', description='TMDBID'),
):
    """
    查询电视剧季列表
    """
    fields = {
        "tmdbid": field_tmdbid,
    }
    return WebAction().api_action(cmd='get_tvseason_list', data=fields)


@api.post('/media/category/list', tags=['media'])
@login_required
def media_category_list_post(
    field_type: str = Form(..., alias='type', description='类型（电影/电视剧/动漫）'),
):
    """
    查询二级分类配置
    """
    fields = {
        "type": field_type,
    }
    return WebAction().api_action(cmd='get_categories', data=fields)


@api.post('/media/info', tags=['media'])
@login_required
def media_info_post(
    field_type: str = Form(..., alias='type', description='类型（MOV/TV）'),
    field_id: str | None = Form(None, alias='id', description='TMDBID/DB:豆瓣ID'),
    field_title: str | None = Form(None, alias='title', description='标题'),
    field_year: str | None = Form(None, alias='year', description='年份'),
    field_rssid: str | None = Form(None, alias='rssid', description='订阅ID'),
):
    """
    识别媒体信息
    """
    fields = {
        "type": field_type,
        "id": field_id,
        "title": field_title,
        "year": field_year,
        "rssid": field_rssid,
    }
    return WebAction().api_action(cmd='media_info', data=fields)


@api.post('/media/detail', tags=['media'])
@login_required
def media_detail_post(
    field_type: str = Form(..., alias='type', description='类型（MOV/TV）'),
    field_tmdbid: str | None = Form(None, alias='tmdbid', description='TMDBID/DB:豆瓣ID'),
):
    """
    查询TMDB媒体详情
    """
    fields = {
        "type": field_type,
        "tmdbid": field_tmdbid,
    }
    return WebAction().api_action(cmd='media_detail', data=fields)


@api.post('/media/similar', tags=['media'])
@login_required
def media_similar_post(
    field_type: str = Form(..., alias='type', description='类型（MOV/TV）'),
    field_tmdbid: str | None = Form(None, alias='tmdbid', description='TMDBID'),
    field_page: int | None = Form(None, alias='page', description='页码'),
):
    """
    根据TMDBID查询类似媒体
    """
    fields = {
        "type": field_type,
        "tmdbid": field_tmdbid,
        "page": field_page,
    }
    return WebAction().api_action(cmd='media_similar', data=fields)


@api.post('/media/recommendations', tags=['media'])
@login_required
def media_recommendations_post(
    field_type: str = Form(..., alias='type', description='类型（MOV/TV）'),
    field_tmdbid: str | None = Form(None, alias='tmdbid', description='TMDBID'),
    field_page: int | None = Form(None, alias='page', description='页码'),
):
    """
    根据TMDBID查询推荐媒体
    """
    fields = {
        "type": field_type,
        "tmdbid": field_tmdbid,
        "page": field_page,
    }
    return WebAction().api_action(cmd='media_recommendations', data=fields)


@api.post('/media/person', tags=['media'])
@login_required
def media_person_list_post(
    field_type: str = Form(..., alias='type', description='类型（MOV/TV）'),
    field_personid: str | None = Form(None, alias='personid', description='演员ID'),
    field_page: int | None = Form(None, alias='page', description='页码'),
):
    """
    查询TMDB演员参演作品
    """
    fields = {
        "type": field_type,
        "personid": field_personid,
        "page": field_page,
    }
    return WebAction().api_action(cmd='person_medias', data=fields)


@api.post('/filterrule/list', tags=['filterrule'])
@login_required
def filter_rule_list_post():
    """
    查询所有过滤规则
    """
    return WebAction().api_action(cmd='get_filterrules')


@api.post('/filterrule/group/add', tags=['filterrule'])
@login_required
def filter_rule_group_add_post(
    field_name: str = Form(..., alias='name', description='名称'),
    field_default: str = Form(..., alias='default', description='默认（Y/N）'),
):
    """
    新增规则组
    """
    fields = {
        "name": field_name,
        "default": field_default,
    }
    return WebAction().api_action(cmd='add_filtergroup', data=fields)


@api.post('/filterrule/group/restore', tags=['filterrule'])
@login_required
def filter_rule_group_restore_post(
    field_groupids: list[str] = Form(..., alias='groupids', description='规则组ID'),
    field_init_rulegroups: list[str] | None = Form(None, alias='init_rulegroups', description='兼容旧客户端字段'),
):
    """
    恢复默认规则组
    """
    fields = {
        "groupids": field_groupids,
        "init_rulegroups": field_init_rulegroups,
    }
    return WebAction().api_action(cmd='restore_filtergroup', data=fields)


@api.post('/filterrule/group/default', tags=['filterrule'])
@login_required
def filter_rule_group_default_post(
    field_id: str = Form(..., alias='id', description='规则组ID'),
):
    """
    设置默认规则组
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='set_default_filtergroup', data=fields)


@api.post('/filterrule/group/delete', tags=['filterrule'])
@login_required
def filter_rule_group_delete_post(
    field_id: str = Form(..., alias='id', description='规则组ID'),
):
    """
    删除规则组
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='del_filtergroup', data=fields)


@api.post('/filterrule/rule/update', tags=['filterrule'])
@login_required
def filter_rule_update_post(
    field_rule_id: int | None = Form(None, alias='rule_id', description='规则ID'),
    field_group_id: int = Form(..., alias='group_id', description='规则组ID'),
    field_rule_name: str = Form(..., alias='rule_name', description='规则名称'),
    field_rule_pri: str = Form(..., alias='rule_pri', description='优先级'),
    field_rule_include: str | None = Form(None, alias='rule_include', description='包含'),
    field_rule_exclude: str | None = Form(None, alias='rule_exclude', description='排除'),
    field_rule_sizelimit: str | None = Form(None, alias='rule_sizelimit', description='大小限制'),
):
    """
    新增/修改规则
    """
    fields = {
        "rule_id": field_rule_id,
        "group_id": field_group_id,
        "rule_name": field_rule_name,
        "rule_pri": field_rule_pri,
        "rule_include": field_rule_include,
        "rule_exclude": field_rule_exclude,
        "rule_sizelimit": field_rule_sizelimit,
    }
    data = fields
    # 仅用于识别旧客户端提交的失效规则，不再对外提供此参数。
    data['rule_free'] = request.form.get('rule_free')
    return WebAction().api_action(cmd='add_filterrule', data=data)


@api.post('/filterrule/rule/delete', tags=['filterrule'])
@login_required
def filter_rule_delete_post(
    field_id: int = Form(..., alias='id', description='规则ID'),
):
    """
    删除规则
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='del_filterrule', data=fields)


@api.post('/filterrule/rule/info', tags=['filterrule'])
@login_required
def filter_rule_info_post(
    field_ruleid: int = Form(..., alias='ruleid', description='规则ID'),
    field_groupid: int = Form(..., alias='groupid', description='规则组ID'),
):
    """
    规则详情
    """
    fields = {
        "ruleid": field_ruleid,
        "groupid": field_groupid,
    }
    return WebAction().api_action(cmd='filterrule_detail', data=fields)


@api.post('/filterrule/rule/share', tags=['filterrule'])
@login_required
def filter_rule_share_post(
    field_id: int = Form(..., alias='id', description='规则组ID'),
):
    """
    分享规则组
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='share_filtergroup', data=fields)


@api.post('/filterrule/rule/import', tags=['filterrule'])
@login_required
def filter_rule_import_post(
    field_content: str = Form(..., alias='content', description='规则内容'),
):
    """
    导入规则组
    """
    fields = {
        "content": field_content,
    }
    return WebAction().api_action(cmd='import_filtergroup', data=fields)


@api.post('/words/group/add', tags=['words'])
@login_required
def words_group_add_post(
    field_tmdb_id: str = Form(..., alias='tmdb_id', description='TMDBID'),
    field_tmdb_type: str = Form(..., alias='tmdb_type', description='类型（movie/tv）'),
):
    """
    新增识别词组
    """
    fields = {
        "tmdb_id": field_tmdb_id,
        "tmdb_type": field_tmdb_type,
    }
    return WebAction().api_action(cmd='add_custom_word_group', data=fields)


@api.post('/words/group/update', tags=['words'])
@login_required
def words_group_update_post(
    field_gid: int = Form(..., alias='gid', description='识别词组ID'),
    field_tmdb_id: int = Form(..., alias='tmdb_id', description='TMDBID'),
):
    """修改识别词组的 TMDB ID"""
    fields = {
        "gid": field_gid,
        "tmdb_id": field_tmdb_id,
    }
    return WebAction().api_action(cmd='update_custom_word_group', data=fields)


@api.post('/words/test', tags=['words'])
@login_required
def words_test_post(
    field_title: str = Form(..., alias='title', description='资源名称'),
):
    """测试当前已保存并启用的识别词规则"""
    fields = {
        "title": field_title,
    }
    return WebAction().api_action(cmd='test_custom_words', data=fields)


@api.post('/words/group/delete', tags=['words'])
@login_required
def words_group_delete_post(
    field_gid: int = Form(..., alias='gid', description='识别词组ID'),
):
    """
    删除识别词组
    """
    fields = {
        "gid": field_gid,
    }
    return WebAction().api_action(cmd='delete_custom_word_group', data=fields)


@api.post('/words/item/update', tags=['words'])
@login_required
def word_item_update_post(
    field_id: int = Form(..., alias='id', description='识别词ID'),
    field_gid: int = Form(..., alias='gid', description='识别词组ID'),
    field_group_type: str = Form(..., alias='group_type', description='媒体类型（1-电影/2-电视剧）'),
    field_new_replaced: str | None = Form(None, alias='new_replaced', description='被替换词'),
    field_new_replace: str | None = Form(None, alias='new_replace', description='替换词'),
    field_new_front: str | None = Form(None, alias='new_front', description='前定位词'),
    field_new_back: str | None = Form(None, alias='new_back', description='后定位词'),
    field_new_offset: str | None = Form(None, alias='new_offset', description='偏移集数'),
    field_new_help: str | None = Form(None, alias='new_help', description='备注'),
    field_type: str = Form(..., alias='type', description='识别词类型（1-屏蔽/2-替换/3-替换+集偏移/4-集偏移）'),
    field_season: str | None = Form(None, alias='season', description='季'),
    field_enabled: str = Form(..., alias='enabled', description='状态（1-启用/0-停用）'),
    field_regex: str | None = Form(None, alias='regex', description='正则表达式（1-使用/0-不使用）'),
):
    """
    新增/修改识别词
    """
    fields = {
        "id": field_id,
        "gid": field_gid,
        "group_type": field_group_type,
        "new_replaced": field_new_replaced,
        "new_replace": field_new_replace,
        "new_front": field_new_front,
        "new_back": field_new_back,
        "new_offset": field_new_offset,
        "new_help": field_new_help,
        "type": field_type,
        "season": field_season,
        "enabled": field_enabled,
        "regex": field_regex,
    }
    return WebAction().api_action(cmd='add_or_edit_custom_word', data=fields)


@api.post('/words/item/info', tags=['words'])
@login_required
def word_item_info_post(
    field_wid: int = Form(..., alias='wid', description='识别词ID'),
):
    """
    识别词详情
    """
    fields = {
        "wid": field_wid,
    }
    return WebAction().api_action(cmd='get_custom_word', data=fields)


@api.post('/words/item/delete', tags=['words'])
@login_required
def word_item_delete_post(
    field_id: int = Form(..., alias='id', description='识别词ID'),
):
    """
    删除识别词
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='delete_custom_word', data=fields)


@api.post('/words/item/status', tags=['words'])
@login_required
def word_item_status_post(
    field_ids_info: list[str] = Form(..., alias='ids_info', description='识别词IDS'),
    field_flag: str = Form(..., alias='flag', description='状态（1/0）'),
):
    """
    设置识别词状态
    """
    fields = {
        "ids_info": field_ids_info,
        "flag": field_flag,
    }
    return WebAction().api_action(cmd='check_custom_words', data=fields)


@api.post('/words/item/export', tags=['words'])
@login_required
def word_item_export_post(
    field_note: str = Form(..., alias='note', description='备注'),
    field_ids_info: str = Form(..., alias='ids_info', description='识别词IDS（@_）'),
):
    """
    导出识别词
    """
    fields = {
        "note": field_note,
        "ids_info": field_ids_info,
    }
    return WebAction().api_action(cmd='export_custom_words', data=fields)


@api.post('/words/item/analyse', tags=['words'])
@login_required
def word_item_analyse_post(
    field_import_code: str = Form(..., alias='import_code', description='识别词代码'),
):
    """
    分析识别词
    """
    fields = {
        "import_code": field_import_code,
    }
    return WebAction().api_action(cmd='analyse_import_custom_words_code', data=fields)


@api.post('/words/item/import', tags=['words'])
@login_required
def word_item_import_post(
    field_import_code: str = Form(..., alias='import_code', description='识别词代码'),
    field_ids_info: list[str] = Form(..., alias='ids_info', description='识别词IDS'),
):
    """
    导入识别词
    """
    fields = {
        "import_code": field_import_code,
        "ids_info": field_ids_info,
    }
    return WebAction().api_action(cmd='import_custom_words', data=fields)


@api.post('/words/list', tags=['words'])
@login_required
def word_list_post():
    """
    查询所有自定义识别词
    """
    return WebAction().api_action(cmd='get_customwords')


@api.post('/sync/directory/update', tags=['sync'])
@login_required
def sync_directory_update_post(
    field_sid: int | None = Form(None, alias='sid', description='同步目录ID'),
    field_from: str = Form(..., alias='from', description='源目录'),
    field_to: str | None = Form(None, alias='to', description='目的目录'),
    field_unknown: str | None = Form(None, alias='unknown', description='未知目录'),
    field_syncmod: str | None = Form(None, alias='syncmod', description='同步模式'),
    field_rename: str | None = Form(None, alias='rename', description='重命名'),
    field_enabled: str | None = Form(None, alias='enabled', description='开启'),
):
    """
    新增/修改同步目录
    """
    fields = {
        "sid": field_sid,
        "from": field_from,
        "to": field_to,
        "unknown": field_unknown,
        "syncmod": field_syncmod,
        "rename": field_rename,
        "enabled": field_enabled,
    }
    return WebAction().api_action(cmd='add_or_edit_sync_path', data=fields)


@api.post('/sync/directory/info', tags=['sync'])
@login_required
def sync_directory_info_post(
    field_sid: int = Form(..., alias='sid', description='同步目录ID'),
):
    """
    同步目录详情
    """
    fields = {
        "sid": field_sid,
    }
    return WebAction().api_action(cmd='get_sync_path', data=fields)


@api.post('/sync/directory/delete', tags=['sync'])
@login_required
def sync_directory_delete_post(
    field_sid: int = Form(..., alias='sid', description='同步目录ID'),
):
    """
    删除同步目录
    """
    fields = {
        "sid": field_sid,
    }
    return WebAction().api_action(cmd='delete_sync_path', data=fields)


@api.post('/sync/directory/status', tags=['sync'])
@login_required
def sync_directory_status_post(
    field_sid: int = Form(..., alias='sid', description='同步目录ID'),
    field_flag: str = Form(..., alias='flag', description='操作（rename/enable）'),
    field_checked: int = Form(..., alias='checked', description='状态（0-否/1-是）'),
):
    """
    设置同步目录状态
    """
    fields = {
        "sid": field_sid,
        "flag": field_flag,
        "checked": field_checked,
    }
    return WebAction().api_action(cmd='check_sync_path', data=fields)


@api.post('/sync/directory/list', tags=['sync'])
@login_required
def sync_directory_list_post():
    """
    查询所有同步目录
    """
    return WebAction().api_action(cmd='get_directorysync')


@api.get('/sync/directory/run', tags=['sync'])
@require_auth
def sync_directory_run_get(
    field_sid: int = Query(..., alias='sid', description='同步目录ID'),
):
    """
    立即运行单个目录同步服务（密钥认证）
    """
    fields = {
        "sid": field_sid,
    }
    return WebAction().api_action(cmd='run_directory_sync', data=fields)


@api.get('/sync/run', tags=['sync'])
@require_auth
def sync_run_get():
    """
    立即运行所有目录同步服务（密钥认证）
    """
    return WebAction().api_action(cmd='sch', data={"item": "sync"})


@api.post('/message/client/update', tags=['message'])
@login_required
def message_client_update_post(
    field_cid: int | None = Form(None, alias='cid', description='ID'),
    field_name: str = Form(..., alias='name', description='名称'),
    field_type: str = Form(..., alias='type', description='类型（wechat/telegram/serverchan/bark/pushplus/iyuu/slack/gotify）'),
    field_config: str = Form(..., alias='config', description='配置项（JSON）'),
    field_switchs: list[str] = Form(..., alias='switchs', description='开关'),
    field_interactive: int = Form(..., alias='interactive', description='是否开启交互（0/1）'),
    field_enabled: int = Form(..., alias='enabled', description='是否启用（0/1）'),
):
    """
    新增/修改通知消息服务渠道
    """
    fields = {
        "cid": field_cid,
        "name": field_name,
        "type": field_type,
        "config": field_config,
        "switchs": field_switchs,
        "interactive": field_interactive,
        "enabled": field_enabled,
    }
    return WebAction().api_action(cmd='update_message_client', data=fields)


@api.post('/message/client/delete', tags=['message'])
@login_required
def message_client_delete_post(
    field_cid: int = Form(..., alias='cid', description='ID'),
):
    """
    删除通知消息服务渠道
    """
    fields = {
        "cid": field_cid,
    }
    return WebAction().api_action(cmd='delete_message_client', data=fields)


@api.post('/message/client/status', tags=['message'])
@login_required
def message_client_status_post(
    field_flag: str = Form(..., alias='flag', description='操作类型（interactive/enable）'),
    field_cid: int = Form(..., alias='cid', description='ID'),
    field_checked: int = Form(..., alias='checked', description='状态（0-否/1-是）'),
):
    """
    设置通知消息服务渠道状态
    """
    fields = {
        "flag": field_flag,
        "cid": field_cid,
        "checked": field_checked,
    }
    return WebAction().api_action(cmd='check_message_client', data=fields)


@api.post('/message/client/info', tags=['message'])
@login_required
def message_client_info_post(
    field_cid: int = Form(..., alias='cid', description='ID'),
):
    """
    查询通知消息服务渠道设置
    """
    fields = {
        "cid": field_cid,
    }
    return WebAction().api_action(cmd='get_message_client', data=fields)


@api.post('/message/client/test', tags=['message'])
@login_required
def message_client_test_post(
    field_type: str = Form(..., alias='type', description='类型（wechat/telegram/serverchan/bark/pushplus/iyuu/slack/gotify）'),
    field_config: str = Form(..., alias='config', description='配置（JSON）'),
):
    """
    测试通知消息服务配置正确性
    """
    fields = {
        "type": field_type,
        "config": field_config,
    }
    return WebAction().api_action(cmd='test_message_client', data=fields)


@api.post('/torrentremover/task/info', tags=['torrentremover'])
@login_required
def torrent_remover_task_info_post(
    field_tid: int = Form(..., alias='tid', description='任务ID'),
):
    """
    查询自动删种任务详情
    """
    fields = {
        "tid": field_tid,
    }
    return WebAction().api_action(cmd='get_torrent_remove_task', data=fields)


@api.post('/torrentremover/task/list', tags=['torrentremover'])
@login_required
def torrent_remover_task_list_post():
    """
    查询所有自动删种任务
    """
    return WebAction().api_action(cmd='get_torrent_remove_task')


@api.post('/torrentremover/task/delete', tags=['torrentremover'])
@login_required
def torrent_remover_task_delete_post(
    field_tid: int = Form(..., alias='tid', description='任务ID'),
):
    """
    删除自动删种任务
    """
    fields = {
        "tid": field_tid,
    }
    return WebAction().api_action(cmd='delete_torrent_remove_task', data=fields)


@api.post('/torrentremover/task/update', tags=['torrentremover'])
@login_required
def torrent_remover_task_update_post(
    field_tid: int | None = Form(None, alias='tid', description='任务ID'),
    field_name: str = Form(..., alias='name', description='名称'),
    field_action: int = Form(..., alias='action', description='动作(1-暂停/2-删除种子/3-删除种子及文件)'),
    field_interval: int = Form(..., alias='interval', description='运行间隔（分钟）'),
    field_enabled: int = Form(..., alias='enabled', description='状态（0-停用/1-启用）'),
    field_samedata: int = Form(..., alias='samedata', description='处理辅种（0-否/1-是）'),
    field_onlynastool: int = Form(..., alias='onlynastool', description='只管理NASTool添加的下载（0-否/1-是）'),
    field_ratio: float | None = Form(None, alias='ratio', description='分享率'),
    field_seeding_time: int | None = Form(None, alias='seeding_time', description='做种时间（小时）'),
    field_upload_avs: int | None = Form(None, alias='upload_avs', description='平均上传速度（KB/S）'),
    field_size: str | None = Form(None, alias='size', description='种子大小（GB）'),
    field_savepath_key: str | None = Form(None, alias='savepath_key', description='保存路径关键词'),
    field_tracker_key: str | None = Form(None, alias='tracker_key', description='tracker关键词'),
    field_downloader: str | None = Form(None, alias='downloader', description='下载器（Qb/Tr）'),
    field_qb_state: str | None = Form(None, alias='qb_state', description='Qb种子状态（多个用;分隔）'),
    field_qb_category: str | None = Form(None, alias='qb_category', description='Qb分类（多个用;分隔）'),
    field_tr_state: str | None = Form(None, alias='tr_state', description='Tr种子状态（多个用;分隔）'),
    field_tr_error_key: str | None = Form(None, alias='tr_error_key', description='Tr错误信息关键词'),
):
    """
    新增/修改自动删种任务
    """
    fields = {
        "tid": field_tid,
        "name": field_name,
        "action": field_action,
        "interval": field_interval,
        "enabled": field_enabled,
        "samedata": field_samedata,
        "onlynastool": field_onlynastool,
        "ratio": field_ratio,
        "seeding_time": field_seeding_time,
        "upload_avs": field_upload_avs,
        "size": field_size,
        "savepath_key": field_savepath_key,
        "tracker_key": field_tracker_key,
        "downloader": field_downloader,
        "qb_state": field_qb_state,
        "qb_category": field_qb_category,
        "tr_state": field_tr_state,
        "tr_error_key": field_tr_error_key,
    }
    return WebAction().api_action(cmd='update_torrent_remove_task', data=fields)


@api.post('/douban/history/list', tags=['douban'])
@login_required
def douban_history_list_post():
    """
    查询豆瓣同步历史记录
    """
    return WebAction().api_action(cmd='get_douban_history')


@api.post('/douban/history/delete', tags=['douban'])
@login_required
def douban_history_delete_post(
    field_id: int = Form(..., alias='id', description='ID'),
):
    """
    删除豆瓣同步历史记录
    """
    fields = {
        "id": field_id,
    }
    return WebAction().api_action(cmd='delete_douban_history', data=fields)


@api.post('/douban/run', tags=['douban'])
@login_required
def douban_run_post():
    """
    立即同步豆瓣数据
    """
    # 返回站点信息
    return WebAction().api_action(cmd='sch', data={"item": "douban"})
