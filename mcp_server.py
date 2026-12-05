#!/usr/bin/env python3
"""
Bilibili MCP Server
B站数据采集 MCP 服务，支持 OpenClaw / Claude Code / Cursor / Cline

功能：搜索视频、抓取评论、获取字幕、弹幕、回复评论
首次运行需扫码登录B站，凭证自动保存复用
"""

import asyncio
import json
import base64
import os
import tempfile
from datetime import datetime
from pathlib import Path
from mcp.server.fastmcp import FastMCP

from bilibili_api import video, search, comment, Credential, dynamic, opus
from bilibili_api import hot, rank, user, session, favorite_list
from bilibili_api.utils.network import Api
from bilibili_api.exceptions import ResponseCodeException
from bilibili_api.video_uploader import (
    VideoUploader, VideoUploaderPage, VideoMeta, Lines,
)
from bilibili_api.utils.picture import Picture
from bilibili_api.login_v2 import QrCodeLogin, QrCodeLoginEvents

# ========== 初始化 ==========

CRED_FILE = Path(__file__).parent / "bili_credential.json"

mcp = FastMCP("bilibili-mcp")


def load_credential() -> Credential:
    """从文件加载凭证"""
    if not CRED_FILE.exists():
        return None
    with open(CRED_FILE) as f:
        data = json.load(f)
    return Credential(
        sessdata=data.get("sessdata", ""),
        bili_jct=data.get("bili_jct", ""),
        buvid3=data.get("buvid3") or "",
        dedeuserid=data.get("dedeuserid", ""),
    )


# ========== 登录会话（进程级缓存） ==========

_login_session: QrCodeLogin | None = None


def get_cred() -> Credential:
    """获取凭证，未登录时引导用户调用 bili_login"""
    cred = load_credential()
    if not cred:
        raise Exception("未登录B站！请先调用 bili_login 工具获取登录二维码，让用户扫码登录。")
    return cred


# ========== Tool: 扫码登录（生成二维码） ==========

@mcp.tool()
async def bili_login() -> str:
    """
    生成B站登录二维码，返回二维码图片（base64）供用户扫码。
    用户扫码后，调用 bili_login_check 检查登录状态。

    Returns:
        包含二维码base64图片数据的JSON，前端可直接渲染为图片展示给用户
    """
    global _login_session

    # 如果已有凭证，直接返回
    cred = load_credential()
    if cred:
        return json.dumps({
            "status": "already_logged_in",
            "message": "已登录B站，无需重复登录",
        }, ensure_ascii=False)

    # 生成新的登录会话
    _login_session = QrCodeLogin()
    await _login_session.generate_qrcode()

    # 获取二维码图片的 base64（无损PNG）
    pic = _login_session.get_qrcode_picture()
    img_base64 = base64.b64encode(pic.content).decode("utf-8")

    # 保存二维码图片到项目根目录
    qr_file = Path(__file__).parent / "qrcode_login.png"
    with open(qr_file, "wb") as f:
        f.write(pic.content)

    # 获取终端文本版二维码（纯文本客户端备用）
    terminal_qr = _login_session.get_qrcode_terminal()

    # 获取原始扫码URL（用户也可以手动在B站App打开）
    qr_url = getattr(_login_session, "_QrCodeLogin__qr_link", "")

    return json.dumps({
        "status": "qrcode_ready",
        "message": "请用B站App扫描二维码登录（180秒内有效）",
        "qrcode_image": f"data:image/png;base64,{img_base64}",
        "qrcode_file": str(qr_file),
        "qrcode_terminal": terminal_qr,
        "qrcode_url": qr_url,
        "next_step": "用户扫码后，请调用 bili_login_check 检查登录状态",
    }, ensure_ascii=False)


# ========== Tool: 检查登录状态 ==========

@mcp.tool()
async def bili_login_check() -> str:
    """
    检查B站扫码登录状态。在用户扫码后调用此工具。
    如果返回 "scanning" 或 "confirming"，请等待几秒后再次调用。
    如果返回 "done"，登录成功，可以使用其他工具了。
    如果返回 "timeout"，需要重新调用 bili_login 生成新二维码。

    Returns:
        当前登录状态
    """
    global _login_session

    if not _login_session:
        # 没有登录会话，检查是否已登录
        cred = load_credential()
        if cred:
            return json.dumps({
                "status": "already_logged_in",
                "message": "已登录B站",
            }, ensure_ascii=False)
        return json.dumps({
            "status": "no_session",
            "message": "没有进行中的登录，请先调用 bili_login 生成二维码",
        }, ensure_ascii=False)

    state = await _login_session.check_state()

    if state == QrCodeLoginEvents.SCAN:
        return json.dumps({
            "status": "scanning",
            "message": "已扫码，等待用户在手机上确认...",
            "next_step": "请等待3秒后再次调用 bili_login_check",
        }, ensure_ascii=False)

    elif state == QrCodeLoginEvents.CONF:
        return json.dumps({
            "status": "confirming",
            "message": "用户已确认，正在处理...",
            "next_step": "请等待2秒后再次调用 bili_login_check",
        }, ensure_ascii=False)

    elif state == QrCodeLoginEvents.TIMEOUT:
        _login_session = None
        # 清理二维码文件
        qr_file = Path(__file__).parent / "qrcode_login.png"
        if qr_file.exists():
            qr_file.unlink()
        return json.dumps({
            "status": "timeout",
            "message": "二维码已过期，请重新调用 bili_login 生成新二维码",
        }, ensure_ascii=False)

    elif state == QrCodeLoginEvents.DONE:
        # 登录成功，保存凭证
        cred = _login_session.get_credential()
        with open(CRED_FILE, "w") as f:
            json.dump({
                "sessdata": cred.sessdata,
                "bili_jct": cred.bili_jct,
                "buvid3": cred.buvid3,
                "dedeuserid": cred.dedeuserid,
            }, f)
        _login_session = None
        # 清理二维码文件
        qr_file = Path(__file__).parent / "qrcode_login.png"
        if qr_file.exists():
            qr_file.unlink()
        return json.dumps({
            "status": "done",
            "message": "登录成功！凭证已保存，现在可以使用所有B站功能了",
        }, ensure_ascii=False)

    return json.dumps({
        "status": "unknown",
        "message": f"未知状态: {state}",
    }, ensure_ascii=False)


# ========== Tool: 登录状态查询 ==========

@mcp.tool()
async def bili_check_credential() -> str:
    """
    检查当前B站登录凭证是否有效

    Returns:
        登录状态信息
    """
    cred = load_credential()
    if not cred:
        return json.dumps({
            "logged_in": False,
            "message": "未登录，请调用 bili_login 进行扫码登录",
        }, ensure_ascii=False)

    # 尝试用凭证请求一下，验证是否过期
    try:
        my_info = await user.User(
            uid=int(cred.dedeuserid), credential=cred
        ).get_user_info()
        return json.dumps({
            "logged_in": True,
            "uid": cred.dedeuserid,
            "username": my_info.get("name", ""),
            "message": "凭证有效",
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({
            "logged_in": False,
            "message": f"凭证可能已过期: {str(e)}，请重新调用 bili_login 登录",
        }, ensure_ascii=False)


# ========== Tool 1: 搜索视频 ==========

@mcp.tool()
async def bili_search(keyword: str, num: int = 10, order: str = "totalrank") -> str:
    """
    搜索B站视频

    Args:
        keyword: 搜索关键词，如"AI Agent"、"大模型教程"
        num: 返回视频数量，默认10，最大50
        order: 排序方式 totalrank=综合 click=播放量 pubdate=最新 dm=弹幕
    
    Returns:
        JSON格式的视频列表，包含标题、BV号、播放量、评论数、UP主等
    """
    order_map = {
        "totalrank": search.OrderVideo.TOTALRANK,
        "click": search.OrderVideo.CLICK,
        "pubdate": search.OrderVideo.PUBDATE,
        "dm": search.OrderVideo.DM,
    }
    order_enum = order_map.get(order, search.OrderVideo.TOTALRANK)

    result = await search.search_by_type(
        keyword=keyword,
        search_type=search.SearchObjectType.VIDEO,
        page=1,
        order_type=order_enum,
    )

    videos = []
    for item in result.get("result", [])[:num]:
        title = item.get("title", "").replace('<em class="keyword">', "").replace("</em>", "")
        videos.append({
            "bvid": item.get("bvid", ""),
            "aid": item.get("aid", 0),
            "title": title,
            "author": item.get("author", ""),
            "play": item.get("play", 0),
            "review": item.get("review", 0),
            "danmaku": item.get("video_review", 0),
            "duration": item.get("duration", ""),
            "description": item.get("description", "")[:200],
        })

    return json.dumps({"keyword": keyword, "count": len(videos), "videos": videos}, ensure_ascii=False)


# ========== Tool 2: 获取评论 ==========

@mcp.tool()
async def bili_comments(bvid: str, num: int = 30) -> str:
    """
    获取B站视频的热门评论

    Args:
        bvid: 视频BV号，如"BV1uNk1YxEJQ"
        num: 获取评论数量，默认30
    
    Returns:
        JSON格式的评论列表，包含用户名、评论内容、点赞数、回复数
    """
    cred = get_cred()
    v = video.Video(bvid=bvid, credential=cred)
    info = await v.get_info()
    aid = info["aid"]

    comments = []
    page = 1
    while len(comments) < num:
        try:
            resp = await comment.get_comments(
                oid=aid,
                type_=comment.CommentResourceType.VIDEO,
                page_index=page,
                order=comment.OrderType.LIKE,
                credential=cred,
            )
            replies = resp.get("replies") or []
            if not replies:
                break

            for r in replies:
                member = r.get("member", {})
                content = r.get("content", {})
                c = {
                    "rpid": r.get("rpid", 0),
                    "user": member.get("uname", ""),
                    "content": content.get("message", ""),
                    "like": r.get("like", 0),
                    "reply_count": r.get("rcount", 0),
                    "time": r.get("ctime", 0),
                }
                # 子评论
                sub_replies = []
                for sub in (r.get("replies") or [])[:2]:
                    sub_replies.append({
                        "user": sub.get("member", {}).get("uname", ""),
                        "content": sub.get("content", {}).get("message", ""),
                        "like": sub.get("like", 0),
                    })
                if sub_replies:
                    c["top_replies"] = sub_replies
                comments.append(c)

            page += 1
            await asyncio.sleep(0.5)
        except Exception as e:
            break

    return json.dumps({"bvid": bvid, "count": len(comments[:num]), "comments": comments[:num]}, ensure_ascii=False)


# ========== Tool 3: 获取字幕 ==========

@mcp.tool()
async def bili_subtitle(bvid: str) -> str:
    """
    获取B站视频的AI字幕（语音转文字）

    Args:
        bvid: 视频BV号，如"BV1uNk1YxEJQ"
    
    Returns:
        视频的完整字幕文本
    """
    cred = get_cred()
    v = video.Video(bvid=bvid, credential=cred)

    info = await v.get_info()
    cid = info.get("cid", 0)
    if not cid and info.get("pages"):
        cid = info["pages"][0].get("cid", 0)

    if not cid:
        return json.dumps({"error": "无法获取cid"}, ensure_ascii=False)

    subtitle_list = await v.get_subtitle(cid=cid)
    subtitles = subtitle_list.get("subtitles", [])

    if not subtitles:
        return json.dumps({"message": "该视频没有字幕"}, ensure_ascii=False)

    # 优先AI中文字幕
    target = None
    for s in subtitles:
        if s.get("lan") in ["ai-zh", "zh-CN", "zh"]:
            target = s
            break
    if not target:
        target = subtitles[0]

    # 下载字幕
    import aiohttp
    sub_url = target.get("subtitle_url", "")
    if sub_url.startswith("//"):
        sub_url = "https:" + sub_url

    async with aiohttp.ClientSession() as session:
        async with session.get(sub_url) as resp:
            sub_data = await resp.json()

    texts = [item.get("content", "") for item in sub_data.get("body", [])]
    full_text = "\n".join(texts)

    return json.dumps({
        "bvid": bvid,
        "title": info.get("title", ""),
        "language": target.get("lan_doc", ""),
        "segments": len(texts),
        "text": full_text,
    }, ensure_ascii=False)


# ========== Tool 4: 获取弹幕 ==========

@mcp.tool()
async def bili_danmaku(bvid: str, num: int = 100) -> str:
    """
    获取B站视频的弹幕

    Args:
        bvid: 视频BV号
        num: 获取弹幕数量，默认100
    
    Returns:
        弹幕列表，包含弹幕文本和出现时间
    """
    cred = get_cred()
    v = video.Video(bvid=bvid, credential=cred)

    danmakus = await v.get_danmakus(page_index=0)
    result = []
    for d in danmakus[:num]:
        result.append({
            "text": d.text,
            "time": d.dm_time,
        })

    return json.dumps({"bvid": bvid, "count": len(result), "danmakus": result}, ensure_ascii=False)


# ========== Tool 5: 视频详情 ==========

@mcp.tool()
async def bili_video_info(bvid: str) -> str:
    """
    获取B站视频的详细信息

    Args:
        bvid: 视频BV号
    
    Returns:
        视频标题、描述、UP主、播放量、评论数、收藏数等详细数据
    """
    cred = get_cred()
    v = video.Video(bvid=bvid, credential=cred)
    info = await v.get_info()
    stat = info.get("stat", {})

    return json.dumps({
        "bvid": info.get("bvid"),
        "aid": info.get("aid"),
        "title": info.get("title"),
        "description": info.get("desc"),
        "author": info.get("owner", {}).get("name"),
        "duration": info.get("duration"),
        "pages": len(info.get("pages", [])),
        "tags": [t.get("tag_name") for t in info.get("tag", []) if t.get("tag_name")],
        "stat": {
            "view": stat.get("view", 0),
            "danmaku": stat.get("danmaku", 0),
            "reply": stat.get("reply", 0),
            "favorite": stat.get("favorite", 0),
            "coin": stat.get("coin", 0),
            "like": stat.get("like", 0),
            "share": stat.get("share", 0),
        },
    }, ensure_ascii=False)


# ========== Tool 6: 回复评论 ==========

@mcp.tool()
async def bili_reply(bvid: str, text: str, rpid: int = 0, root: int = 0) -> str:
    """
    在B站视频下发表评论或回复某条评论

    Args:
        bvid: 视频BV号
        text: 评论/回复的文本内容
        rpid: 要回复的目标评论ID（0表示发表新评论）
        root: 楼层根评论ID（回复一级评论时不用填，回复楼中楼时填根评论ID）
    
    Returns:
        发表结果
    """
    cred = get_cred()
    v = video.Video(bvid=bvid, credential=cred)
    info = await v.get_info()
    aid = info["aid"]

    try:
        if rpid == 0:
            # 发表新评论
            result = await comment.send_comment(
                text=text,
                oid=aid,
                type_=comment.CommentResourceType.VIDEO,
                credential=cred,
            )
        else:
            # 回复评论
            # root=0 表示回复一级评论，root=rpid
            # root!=0 表示回复楼中楼，root=根评论，parent=目标评论
            actual_root = root if root != 0 else rpid
            result = await comment.send_comment(
                text=text,
                oid=aid,
                type_=comment.CommentResourceType.VIDEO,
                root=actual_root,
                parent=rpid,
                credential=cred,
            )

        return json.dumps({"success": True, "message": "评论发送成功"}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, ensure_ascii=False)


# ========== Tool 7: 批量采集 ==========

@mcp.tool()
async def bili_crawl(keyword: str, max_videos: int = 5, comments_per_video: int = 20, get_subtitles: bool = True) -> str:
    """
    批量采集：搜索B站视频并抓取每个视频的评论和字幕

    Args:
        keyword: 搜索关键词
        max_videos: 最多采集视频数，默认5
        comments_per_video: 每个视频采集评论数，默认20
        get_subtitles: 是否获取字幕，默认True
    
    Returns:
        包含视频信息、评论和字幕的完整采集数据
    """
    cred = get_cred()

    # 搜索
    search_result = await search.search_by_type(
        keyword=keyword,
        search_type=search.SearchObjectType.VIDEO,
        page=1,
        order_type=search.OrderVideo.TOTALRANK,
    )

    results = []
    for item in search_result.get("result", [])[:max_videos]:
        bvid = item.get("bvid", "")
        if not bvid:
            continue

        title = item.get("title", "").replace('<em class="keyword">', "").replace("</em>", "")
        video_data = {
            "bvid": bvid,
            "title": title,
            "author": item.get("author", ""),
            "play": item.get("play", 0),
            "review": item.get("review", 0),
        }

        # 评论
        comments_json = await bili_comments(bvid=bvid, num=comments_per_video)
        comments_data = json.loads(comments_json)

        # 字幕
        subtitle_text = ""
        if get_subtitles:
            try:
                subtitle_json = await bili_subtitle(bvid=bvid)
                subtitle_data = json.loads(subtitle_json)
                subtitle_text = subtitle_data.get("text", "")
            except:
                pass

        results.append({
            "video": video_data,
            "comments": comments_data.get("comments", []),
            "subtitle_text": subtitle_text,
        })

        await asyncio.sleep(1)

    return json.dumps({
        "keyword": keyword,
        "video_count": len(results),
        "total_comments": sum(len(r["comments"]) for r in results),
        "results": results,
    }, ensure_ascii=False)


# ========== 辅助：封面处理 ==========

import subprocess


def _extract_cover_from_video(video_path: str) -> Picture:
    """从视频第3秒截取一帧作为封面，返回 Picture 对象"""
    tmp_cover = os.path.join(tempfile.gettempdir(), f"bili_cover_{os.getpid()}.png")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "3", "-i", video_path,
             "-vframes", "1", "-q:v", "2", tmp_cover],
            capture_output=True, timeout=30,
        )
        if os.path.isfile(tmp_cover) and os.path.getsize(tmp_cover) > 0:
            return Picture.from_file(tmp_cover)
    finally:
        if os.path.isfile(tmp_cover):
            os.remove(tmp_cover)
    # fallback: 第0秒
    tmp_cover2 = os.path.join(tempfile.gettempdir(), f"bili_cover2_{os.getpid()}.png")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "0", "-i", video_path,
             "-vframes", "1", "-q:v", "2", tmp_cover2],
            capture_output=True, timeout=30,
        )
        if os.path.isfile(tmp_cover2) and os.path.getsize(tmp_cover2) > 0:
            return Picture.from_file(tmp_cover2)
    finally:
        if os.path.isfile(tmp_cover2):
            os.remove(tmp_cover2)
    raise RuntimeError(f"无法从视频截取封面: {video_path}")




@mcp.tool()
async def bili_send_dynamic(
    text: str,
    images: list[str] | None = None,
    topic_id: int = 0,
    schedule_time: int = 0,
) -> str:
    """
    发布B站图文动态

    Args:
        text: 动态文本内容，支持@和表情（如 [doge]）
        images: 图片列表，每项可以是本地文件路径或图片URL，最多9张。为空则发布纯文字动态
        topic_id: 话题ID（可选，0表示不关联话题）
        schedule_time: 定时发布的Unix时间戳（可选，0表示立即发布）

    Returns:
        发布结果，包含动态ID
    """
    if not text or not text.strip():
        return json.dumps({"success": False, "error": "text 不能为空"}, ensure_ascii=False)

    cred = get_cred()

    dyn = dynamic.BuildDynamic.empty()
    dyn.add_plain_text(text.strip())
    # 上传图片
    if images:
        for img_path in images[:9]:
            try:
                if not img_path or not img_path.strip():
                    continue
                img_path = img_path.strip()
                if img_path.startswith(("http://", "https://")):
                    pic = await Picture.async_from_url(img_path)
                else:
                    if not os.path.isfile(img_path):
                        return json.dumps({"success": False, "error": f"图片文件不存在: {img_path}"}, ensure_ascii=False)
                    pic = Picture.from_file(img_path)
                dyn.add_image(pic)
            except Exception as e:
                return json.dumps({"success": False, "error": f"图片处理失败: {img_path} - {str(e)}"}, ensure_ascii=False)

    if topic_id:
        dyn.set_topic(topic_id)

    if schedule_time > 0:
        dyn.set_send_time(schedule_time)

    try:
        result = await dynamic.send_dynamic(info=dyn, credential=cred)
        return json.dumps({
            "success": True,
            "message": "动态发布成功",
            "data": result if isinstance(result, dict) else str(result),
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, ensure_ascii=False)


# ========== Tool 9: 上传视频 ==========

@mcp.tool()
async def bili_upload_video(
    video_path: str,
    title: str,
    desc: str = "",
    tid: int = 124,
    tags: str = "AI",
    cover_path: str = "",
    source: str = "",
    dynamic_text: str = "",
    no_reprint: bool = True,
) -> str:
    """
    上传视频到B站

    Args:
        video_path: 视频文件的本地路径
        title: 视频标题（最多80字）
        desc: 视频简介描述
        tid: 分区ID，默认124（趣味科普人文-社科·法律·心理）。
             常用分区：17=单机游戏 21=日常 95=数码 122=野生技术协会
             124=社科 160=生活记录 171=电子竞技 183=影视杂谈
             188=科技资讯 201=科学 207=财经商业 208=科技 209=手工
             230=其他(生活) 231=美食 234=健身 32=完结动画
        tags: 标签，逗号分隔，如"AI,教程,编程"（至少1个标签）
        cover_path: 封面图片路径（可选，不填则B站自动截取）
        source: 转载来源URL（非原创时必填）
        dynamic_text: 粉丝动态文本（可选，投稿时同步发布的动态内容）
        no_reprint: 是否启用未经作者授权禁止转载，默认True

    Returns:
        上传结果，包含BV号
    """
    # ---- 参数校验 ----
    if not video_path or not video_path.strip():
        return json.dumps({"success": False, "error": "video_path 不能为空，请提供视频文件的本地路径"}, ensure_ascii=False)

    video_path = video_path.strip()
    if not os.path.isfile(video_path):
        return json.dumps({"success": False, "error": f"视频文件不存在: {video_path}"}, ensure_ascii=False)

    if not title or not title.strip():
        return json.dumps({"success": False, "error": "title 不能为空"}, ensure_ascii=False)

    cred = get_cred()

    try:
        # 准备分P
        page = VideoUploaderPage(
            path=video_path,
            title=title.strip()[:80],
            description=(desc or "")[:250],
        )

        # 标签处理
        tag_list = [t.strip() for t in (tags or "").split(",") if t.strip()]
        if not tag_list:
            tag_list = ["视频"]

        # 判断原创/转载
        is_original = not bool(source and source.strip())

        # 封面：用户提供 > 自动从视频截取
        if cover_path and cover_path.strip() and os.path.isfile(cover_path.strip()):
            cover_pic = Picture.from_file(cover_path.strip())
        else:
            cover_pic = _extract_cover_from_video(video_path)

        meta = VideoMeta(
            tid=tid,
            title=title.strip()[:80],
            desc=desc or "",
            cover=cover_pic,
            tags=tag_list,
            original=is_original,
            source=source.strip() if source and source.strip() else None,
            no_reprint=no_reprint if is_original else False,
            dynamic=dynamic_text.strip() if dynamic_text and dynamic_text.strip() else None,
        )

        uploader = VideoUploader(
            pages=[page],
            meta=meta,
            credential=cred,
        )

        # 上传事件回调（记录进度）
        progress_info = {"phase": "初始化"}

        @uploader.on("__ALL__")
        async def on_event(data: dict):
            progress_info["phase"] = str(data)

        result = await uploader.start()
        return json.dumps({
            "success": True,
            "message": "视频上传成功",
            "data": result if isinstance(result, dict) else str(result),
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({
            "success": False,
            "error": str(e),
            "last_phase": progress_info.get("phase", "unknown") if "progress_info" in dir() else "init",
        }, ensure_ascii=False)


# ========== Tool 10: 上传多P视频 ==========

@mcp.tool()
async def bili_upload_video_multi(
    video_paths: list[str],
    page_titles: list[str],
    title: str,
    desc: str = "",
    tid: int = 124,
    tags: str = "AI",
    cover_path: str = "",
    source: str = "",
) -> str:
    """
    上传多P视频到B站（多个分P合并为一个投稿）

    Args:
        video_paths: 视频文件路径列表，如["/path/p1.mp4", "/path/p2.mp4"]
        page_titles: 各分P标题列表，与video_paths一一对应
        title: 视频总标题
        desc: 视频简介
        tid: 分区ID，默认124
        tags: 标签，逗号分隔
        cover_path: 封面图片路径（可选）
        source: 转载来源URL（非原创时必填）

    Returns:
        上传结果
    """
    cred = get_cred()

    if not video_paths:
        return json.dumps({"success": False, "error": "video_paths 不能为空"}, ensure_ascii=False)
    if not page_titles:
        return json.dumps({"success": False, "error": "page_titles 不能为空"}, ensure_ascii=False)
    if len(video_paths) != len(page_titles):
        return json.dumps({"success": False, "error": "video_paths 和 page_titles 数量必须一致"}, ensure_ascii=False)

    try:
        pages = []
        for i, vp in enumerate(video_paths):
            vp = (vp or "").strip()
            if not vp or not os.path.isfile(vp):
                return json.dumps({"success": False, "error": f"文件不存在: {vp}"}, ensure_ascii=False)
            pages.append(VideoUploaderPage(
                path=vp,
                title=(page_titles[i] or "").strip()[:80] or f"P{i+1}",
                description="",
            ))

        tag_list = [t.strip() for t in (tags or "").split(",") if t.strip()] or ["视频"]
        is_original = not bool(source and source.strip())

        # 封面：用户提供 > 从第一个视频自动截取
        if cover_path and cover_path.strip() and os.path.isfile(cover_path.strip()):
            cover_pic = Picture.from_file(cover_path.strip())
        else:
            cover_pic = _extract_cover_from_video(pages[0].path)

        meta = VideoMeta(
            tid=tid,
            title=(title or "").strip()[:80],
            desc=desc or "",
            cover=cover_pic,
            tags=tag_list,
            original=is_original,
            source=source.strip() if source and source.strip() else None,
        )

        uploader = VideoUploader(pages=pages, meta=meta, credential=cred)

        result = await uploader.start()
        return json.dumps({
            "success": True,
            "message": f"多P视频上传成功（共{len(pages)}P）",
            "data": result if isinstance(result, dict) else str(result),
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, ensure_ascii=False)


# ========== Tool 11: 发布专栏文章 (Opus) ==========

@mcp.tool()
async def bili_send_opus(
    title: str,
    content: str,
    images: list[str] | None = None,
    category_id: int = 0,
) -> str:
    """
    发布B站图文（Opus，新版专栏）

    Args:
        title: 文章标题
        content: 文章正文内容（纯文本，段落用换行分隔）
        images: 文章中插入的图片路径或URL列表（可选）
        category_id: 分类ID（可选，0表示不指定）

    Returns:
        发布结果
    """
    cred = get_cred()

    dyn = dynamic.BuildDynamic.empty()

    # 专栏动态以纯文本+图片方式构建
    # 标题作为第一行加粗
    full_text = f"【{title}】\n\n{content}"
    dyn.add_plain_text(full_text)

    if images:
        for img_path in images:
            try:
                if not img_path or not img_path.strip():
                    continue
                img_path = img_path.strip()
                if img_path.startswith(("http://", "https://")):
                    pic = await Picture.async_from_url(img_path)
                else:
                    pic = Picture.from_file(img_path)
                dyn.add_image(pic)
            except Exception as e:
                pass  # 图片失败不阻断发布

    try:
        result = await dynamic.send_dynamic(info=dyn, credential=cred)
        return json.dumps({
            "success": True,
            "message": "图文发布成功",
            "data": result if isinstance(result, dict) else str(result),
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, ensure_ascii=False)


# ========== Tool 12: 查询分区列表 ==========

@mcp.tool()
async def bili_video_zones() -> str:
    """
    获取B站视频常用分区ID列表，供上传视频时选择tid参数

    Returns:
        常用分区ID及名称
    """
    zones = {
        "科技": {
            188: "科技资讯", 122: "野生技术协会", 95: "数码",
            208: "科技", 209: "手工",
        },
        "知识": {
            201: "科学", 124: "社科·法律·心理", 207: "财经商业",
            228: "人文历史", 36: "科技(知识)",
        },
        "生活": {
            21: "日常", 160: "生活记录", 230: "其他",
            231: "美食", 234: "健身", 161: "搞笑",
        },
        "游戏": {
            17: "单机游戏", 171: "电子竞技", 172: "手机游戏",
            65: "网络游戏",
        },
        "影视": {
            183: "影视杂谈", 138: "搞笑", 182: "影视剪辑",
        },
        "动画": {
            32: "完结动画", 33: "连载动画", 51: "MAD·AMV",
        },
        "音乐": {
            28: "原创音乐", 31: "翻唱", 59: "演奏",
        },
    }
    return json.dumps(zones, ensure_ascii=False)


# ========================================================================
#                        V1.2 — 数据分析 & 互动运营
# ========================================================================


# ========== Tool 13: 热门视频 ==========

@mcp.tool()
async def bili_hot_videos(pn: int = 1, ps: int = 20) -> str:
    """
    获取B站当前热门视频列表

    Args:
        pn: 页码，默认1
        ps: 每页数量，默认20，最大50

    Returns:
        热门视频列表，包含标题、播放量、UP主等
    """
    result = await hot.get_hot_videos(pn=pn, ps=min(ps, 50))
    videos = []
    for item in result.get("list", []):
        stat = item.get("stat", {})
        videos.append({
            "bvid": item.get("bvid", ""),
            "title": item.get("title", ""),
            "author": item.get("owner", {}).get("name", ""),
            "play": stat.get("view", 0),
            "like": stat.get("like", 0),
            "danmaku": stat.get("danmaku", 0),
            "reply": stat.get("reply", 0),
            "desc": (item.get("desc", "") or "")[:100],
            "duration": item.get("duration", 0),
            "tname": item.get("tname", ""),
        })
    return json.dumps({"page": pn, "count": len(videos), "videos": videos}, ensure_ascii=False)


# ========== Tool 14: 热搜关键词 ==========

@mcp.tool()
async def bili_hot_buzzwords(page_num: int = 1, page_size: int = 20) -> str:
    """
    获取B站热搜词/热门关键词

    Args:
        page_num: 页码，默认1
        page_size: 每页数量，默认20

    Returns:
        热搜词列表
    """
    result = await hot.get_hot_buzzwords(page_num=page_num, page_size=page_size)
    return json.dumps(result, ensure_ascii=False)


# ========== Tool 15: 每周必看 ==========

@mcp.tool()
async def bili_weekly_hot(week: int = 0) -> str:
    """
    获取B站每周必看视频推荐

    Args:
        week: 期数（0表示获取期数列表，>0表示获取该期的视频）

    Returns:
        每周必看期数列表或指定期的视频列表
    """
    if week <= 0:
        result = await hot.get_weekly_hot_videos_list()
        return json.dumps(result, ensure_ascii=False)
    else:
        result = await hot.get_weekly_hot_videos(week=week)
        return json.dumps(result, ensure_ascii=False)


# ========== Tool 16: 排行榜 ==========

@mcp.tool()
async def bili_rank(category: str = "all", day: int = 3) -> str:
    """
    获取B站各分区排行榜

    Args:
        category: 分区名，可选值：
            all=全站 original=原创 rookie=新人
            douga=动画 music=音乐 dance=舞蹈 game=游戏
            knowledge=知识 technology=科技 sports=运动 car=汽车
            life=生活 food=美食 animal=动物 fashion=时尚
            ent=娱乐 cinephile=影视
        day: 时间维度，3=三日 7=七日

    Returns:
        排行榜视频列表
    """
    type_map = {
        "all": rank.RankType.All, "original": rank.RankType.Original,
        "rookie": rank.RankType.Rookie, "douga": rank.RankType.Douga,
        "music": rank.RankType.Music, "dance": rank.RankType.Dance,
        "game": rank.RankType.Game, "knowledge": rank.RankType.Knowledge,
        "technology": rank.RankType.Technology, "sports": rank.RankType.Sports,
        "car": rank.RankType.Car, "life": rank.RankType.Life,
        "food": rank.RankType.Food, "animal": rank.RankType.Animal,
        "fashion": rank.RankType.Fashion, "ent": rank.RankType.Ent,
        "cinephile": rank.RankType.Cinephile,
    }
    day_map = {3: rank.RankDayType.THREE_DAY, 7: rank.RankDayType.WEEK}

    rank_type = type_map.get(category.lower(), rank.RankType.All)
    rank_day = day_map.get(day, rank.RankDayType.THREE_DAY)

    result = await rank.get_rank(type_=rank_type, day=rank_day)
    videos = []
    for item in result.get("list", []):
        stat = item.get("stat", {})
        videos.append({
            "bvid": item.get("bvid", ""),
            "title": item.get("title", ""),
            "author": item.get("owner", {}).get("name", ""),
            "play": stat.get("view", 0),
            "like": stat.get("like", 0),
            "coin": stat.get("coin", 0),
            "score": item.get("score", 0),
            "tname": item.get("tname", ""),
        })
    return json.dumps({"category": category, "day": day, "count": len(videos), "videos": videos}, ensure_ascii=False)


# ========== Tool 17: 用户信息 ==========

@mcp.tool()
async def bili_user_info(uid: int) -> str:
    """
    获取B站用户的详细信息

    Args:
        uid: 用户UID

    Returns:
        用户昵称、粉丝数、关注数、签名、等级、视频数等
    """
    cred = get_cred()
    u = user.User(uid=uid, credential=cred)
    info = await u.get_user_info()

    # 尝试获取UP主数据
    up_stat = {}
    try:
        up_stat = await u.get_up_stat()
    except:
        pass

    relation = {}
    try:
        relation = await u.get_relation_info()
    except:
        pass

    return json.dumps({
        "uid": uid,
        "name": info.get("name", ""),
        "sign": info.get("sign", ""),
        "level": info.get("level", 0),
        "face": info.get("face", ""),
        "fans": relation.get("follower", info.get("follower", 0)),
        "following": relation.get("following", info.get("following", 0)),
        "likes": up_stat.get("likes", 0),
        "archive_view": up_stat.get("archive", {}).get("view", 0),
        "article_view": up_stat.get("article", {}).get("view", 0),
        "is_senior_member": info.get("is_senior_member", 0),
        "top_photo": info.get("top_photo", ""),
    }, ensure_ascii=False)


# ========== Tool 18: 用户视频列表 ==========

@mcp.tool()
async def bili_user_videos(uid: int, pn: int = 1, ps: int = 30, order: str = "pubdate", keyword: str = "") -> str:
    """
    获取B站用户的投稿视频列表

    Args:
        uid: 用户UID
        pn: 页码，默认1
        ps: 每页数量，默认30
        order: 排序方式 pubdate=最新 click=播放量 stow=收藏
        keyword: 搜索关键词（在该用户视频中搜索）

    Returns:
        视频列表
    """
    cred = get_cred()
    u = user.User(uid=uid, credential=cred)

    order_map = {
        "pubdate": user.VideoOrder.PUBDATE,
        "click": user.VideoOrder.VIEW,
        "stow": user.VideoOrder.FAVORITE,
    }
    order_enum = order_map.get(order, user.VideoOrder.PUBDATE)

    result = await u.get_videos(pn=pn, ps=ps, order=order_enum, keyword=keyword)
    videos = []
    for item in result.get("list", {}).get("vlist", []):
        videos.append({
            "bvid": item.get("bvid", ""),
            "title": item.get("title", ""),
            "play": item.get("play", 0),
            "comment": item.get("comment", 0),
            "created": item.get("created", 0),
            "length": item.get("length", ""),
            "description": (item.get("description", "") or "")[:100],
        })
    return json.dumps({
        "uid": uid,
        "page": pn,
        "total": result.get("page", {}).get("count", 0),
        "count": len(videos),
        "videos": videos,
    }, ensure_ascii=False)


# ========== Tool 19: 收藏夹列表 ==========

@mcp.tool()
async def bili_favorite_lists(uid: int = 0) -> str:
    """
    获取用户的收藏夹列表

    Args:
        uid: 用户UID（0表示获取自己的收藏夹）

    Returns:
        收藏夹列表，包含ID、名称、视频数量
    """
    cred = get_cred()
    if uid == 0:
        # 从凭证获取自己的UID
        import json as _json
        with open(CRED_FILE) as f:
            data = _json.load(f)
        uid = int(data.get("dedeuserid", 0))

    result = await favorite_list.get_video_favorite_list(uid=uid, credential=cred)
    fav_lists = []
    for item in (result.get("list", []) or []):
        fav_lists.append({
            "id": item.get("id", 0),
            "title": item.get("title", ""),
            "media_count": item.get("media_count", 0),
            "fav_state": item.get("fav_state", 0),
        })
    return json.dumps({"uid": uid, "count": len(fav_lists), "lists": fav_lists}, ensure_ascii=False)


# ========== Tool 20: 收藏夹内容 ==========

@mcp.tool()
async def bili_favorite_content(media_id: int, page: int = 1, keyword: str = "") -> str:
    """
    获取收藏夹内的视频列表

    Args:
        media_id: 收藏夹ID（从 bili_favorite_lists 获取）
        page: 页码，默认1
        keyword: 搜索关键词（在收藏夹内搜索）

    Returns:
        收藏夹内的视频列表
    """
    cred = get_cred()
    result = await favorite_list.get_video_favorite_list_content(
        media_id=media_id,
        page=page,
        keyword=keyword if keyword else None,
        credential=cred,
    )
    medias = []
    for item in (result.get("medias", []) or []):
        medias.append({
            "bvid": item.get("bvid", ""),
            "title": item.get("title", ""),
            "play": item.get("cnt_info", {}).get("play", 0),
            "collect": item.get("cnt_info", {}).get("collect", 0),
            "author": item.get("upper", {}).get("name", ""),
            "duration": item.get("duration", 0),
            "fav_time": item.get("fav_time", 0),
        })
    return json.dumps({
        "media_id": media_id,
        "page": page,
        "has_more": result.get("has_more", False),
        "count": len(medias),
        "medias": medias,
    }, ensure_ascii=False)


# ========== Tool 21: 发私信 ==========

@mcp.tool()
async def bili_send_message(receiver_uid: int, text: str) -> str:
    """
    给B站用户发送私信

    Args:
        receiver_uid: 接收者的UID
        text: 私信文本内容

    Returns:
        发送结果
    """
    cred = get_cred()

    if not text or not text.strip():
        return json.dumps({"success": False, "error": "text 不能为空"}, ensure_ascii=False)

    try:
        result = await session.send_msg(
            credential=cred,
            receiver_id=receiver_uid,
            msg_type=session.EventType.TEXT,
            content=text.strip(),
        )
        return json.dumps({
            "success": True,
            "message": f"私信已发送给UID:{receiver_uid}",
            "data": result if isinstance(result, dict) else str(result),
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, ensure_ascii=False)


# ========== Tool 22: 未读消息 ==========

@mcp.tool()
async def bili_unread_messages() -> str:
    """
    获取B站未读消息数（私信、@、回复、点赞等）

    Returns:
        各类未读消息数量
    """
    cred = get_cred()
    try:
        result = await session.get_unread_messages(credential=cred)
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


# ========== Tool 23: 最近收到的回复 ==========

@mcp.tool()
async def bili_received_replies() -> str:
    """
    获取最近收到的评论回复通知

    Returns:
        回复列表
    """
    cred = get_cred()
    try:
        result = await session.get_replies(credential=cred)
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


# ========== Tool 24: 最近收到的@和点赞 ==========

@mcp.tool()
async def bili_received_at_and_likes() -> str:
    """
    获取最近收到的@提及和点赞通知

    Returns:
        包含 at 和 likes 两部分的通知数据
    """
    cred = get_cred()
    result = {}
    try:
        result["at"] = await session.get_at(credential=cred)
    except Exception as e:
        result["at_error"] = str(e)
    try:
        result["likes"] = await session.get_likes(credential=cred)
    except Exception as e:
        result["likes_error"] = str(e)
    return json.dumps(result, ensure_ascii=False)


# ========== 个人数据工具：观看历史 / 投币记录 / 关注列表 ==========
# 实现基于 bilibili-api-python 17.4.2：
# - 关注列表：库里现成的 user.User.get_followings
# - 观看历史：库里现成的 user.get_self_history_new（接口 x/web-interface/history/cursor）
# - 投币记录：库里只有余额查询，没有记录接口；直接用 Api 类
#   调网页版接口 x/member/web/coin/log

@mcp.tool()
async def bili_watch_history(ps: int = 20, type: str = "all", view_at: int = 0, max_oid: int = 0, business: str = "") -> str:
    """
    获取自己的观看历史记录（新版游标接口）

    Args:
        ps: 每页条数，默认20，最大30（接口限制，超过30会报错）
        type: 分类 all=全部 archive=稿件 live=直播 article=专栏，默认all
        view_at: 游标时间戳，传上一页返回的 cursor.view_at 可翻到更早的记录，0表示从最新开始
        max_oid: 游标oid，传上一页返回的 cursor.max，0表示从最新开始
        business: 游标业务类型，传上一页返回的 cursor.business，空表示从最新开始

    Returns:
        历史记录列表，每条含标题、BV号、作者、观看时间、观看进度/总时长、是否看完，
        以及下一页的游标（cursor）
    """
    cred = get_cred()
    ps = max(1, min(int(ps), 30))
    type_map = {
        "all": user.HistoryType.ALL,
        "archive": user.HistoryType.archive,
        "live": user.HistoryType.live,
        "article": user.HistoryType.article,
    }
    history_type = type_map.get(type, user.HistoryType.ALL)
    business_map = {
        "archive": user.HistoryBusinessType.archive,
        "pgc": user.HistoryBusinessType.pgc,
        "live": user.HistoryBusinessType.live,
        "article-list": user.HistoryBusinessType.article_list,
        "article": user.HistoryBusinessType.article,
    }
    business_enum = business_map.get(business) if business else None
    result = await user.get_self_history_new(
        credential=cred,
        _type=history_type,
        ps=ps,
        view_at=view_at if view_at else None,
        max=max_oid if max_oid else None,
        business=business_enum,
    )
    items = []
    for item in (result.get("list", []) or []):
        hist = item.get("history") or {}
        bvid = hist.get("bvid", "")
        if not bvid:
            uri = item.get("uri", "")
            if "/video/" in uri:
                bvid = uri.split("/video/")[1].split("?")[0].split("/")[0]
        view_ts = item.get("view_at", 0)
        items.append({
            "title": item.get("title", "") or item.get("show_title", ""),
            "bvid": bvid,
            "author_name": item.get("author_name", ""),
            "author_mid": item.get("author_mid", 0),
            "view_at": view_ts,
            "view_time": datetime.fromtimestamp(view_ts).strftime("%Y-%m-%d %H:%M:%S") if view_ts else "",
            "progress": item.get("progress", 0),
            "duration": item.get("duration", 0),
            "is_finish": bool(item.get("is_finish", 0)),
            "business": hist.get("business", ""),
            "uri": item.get("uri", ""),
        })
    cursor = result.get("cursor") or {}
    return json.dumps({
        "count": len(items),
        "items": items,
        "cursor": {
            "max": cursor.get("max", 0),
            "view_at": cursor.get("view_at", 0),
            "business": cursor.get("business", ""),
        },
    }, ensure_ascii=False)


@mcp.tool()
async def bili_coin_log(pn: int = 1, ps: int = 20) -> str:
    """
    获取自己的硬币变动记录（投币 / 登录奖励等）

    Args:
        pn: 页码，默认1（实测该接口会忽略 pn/ps，始终返回最近的全部记录）
        ps: 每页条数，默认20（实测该接口会忽略 pn/ps，始终返回最近的全部记录）

    Returns:
        硬币变动记录列表，每条含时间、变动数量（正数为获得、负数为投出）、原因。
        投币记录的原因里会写明投给了哪个视频。
    """
    cred = get_cred()
    api = {"url": "https://api.bilibili.com/x/member/web/coin/log", "method": "GET", "verify": True}
    result = await Api(**api, credential=cred).update_params(pn=pn, ps=ps).result
    items = []
    for item in (result.get("list", []) or []):
        items.append({
            "time": item.get("time", ""),
            "delta": item.get("delta", 0),
            "reason": item.get("reason", ""),
        })
    return json.dumps({
        "count": result.get("count", len(items)),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_followings(uid: int = 0, pn: int = 1, ps: int = 50, attention: bool = False, order: str = "desc") -> str:
    """
    获取用户的关注列表

    Args:
        uid: 用户UID，0表示自己的关注列表，默认0
        pn: 页码，默认1（查自己的可以翻页，不受前5页限制）
        ps: 每页条数，默认50，最大50（接口每页最多返回50条）
        attention: 是否按“最常访问”排序，否则按关注顺序，默认False
        order: 排序 desc=倒序 asc=正序，默认desc

    Returns:
        关注列表，每条含UID、昵称、签名、头像、关注时间、认证信息
    """
    cred = get_cred()
    if uid == 0:
        with open(CRED_FILE) as f:
            data = json.load(f)
        uid = int(data.get("dedeuserid", 0))
    ps = max(1, min(int(ps), 50))
    pn = max(1, int(pn))
    order_map = {"desc": user.OrderType.desc, "asc": user.OrderType.asc}
    order_enum = order_map.get(order, user.OrderType.desc)
    u = user.User(uid=uid, credential=cred)
    result = await u.get_followings(pn=pn, ps=ps, attention=attention, order=order_enum)
    items = []
    for item in (result.get("list", []) or []):
        ft = item.get("follow_time", 0) or item.get("mtime", 0)
        follow_date = ""
        if isinstance(ft, int) and ft:
            follow_date = datetime.fromtimestamp(ft).strftime("%Y-%m-%d %H:%M:%S")
        verify = item.get("official_verify") or {}
        items.append({
            "mid": item.get("mid", 0),
            "uname": item.get("uname", ""),
            "sign": item.get("sign", ""),
            "face": item.get("face", ""),
            "follow_time": ft,
            "follow_date": follow_date,
            "official_verify": verify.get("desc", ""),
            "vip_type": (item.get("vip") or {}).get("vipType", 0),
            "special": bool(item.get("special", 0)),
        })
    return json.dumps({
        "uid": uid,
        "page": pn,
        "total": result.get("total", 0),
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)


# ========== 个人数据工具（第二批）==========
# 和第一批（观看历史、投币记录、关注列表）同一类：只读、读自己的个人数据。
# 全部用 bilibili-api-python 的 user 模块或 Api 直接调用；不含任何写操作。

def _get_self_uid() -> int:
    """从凭证文件里取自己的 UID。"""
    with open(CRED_FILE) as f:
        data = json.load(f)
    return int(data.get("dedeuserid", 0))


@mcp.tool()
async def bili_toview() -> str:
    """
    获取自己的“稍后再看”列表

    Returns:
        稍后再看的视频列表，每条含 aid、标题、UP主、时长、发布时间、播放量
    """
    cred = get_cred()
    api = {"url": "https://api.bilibili.com/x/v2/history/toview", "method": "GET", "verify": True}
    result = await Api(**api, credential=cred).result
    items = []
    for item in (result.get("list", []) or []):
        owner = item.get("owner") or {}
        stat = item.get("stat") or {}
        pub = item.get("pubdate", 0)
        items.append({
            "aid": item.get("aid", 0),
            "title": item.get("title", ""),
            "owner_name": owner.get("name", ""),
            "owner_mid": owner.get("mid", 0),
            "duration": item.get("duration", 0),
            "pubdate": datetime.fromtimestamp(pub).strftime("%Y-%m-%d %H:%M:%S") if pub else "",
            "view": stat.get("view", 0),
            "danmaku": stat.get("danmaku", 0),
        })
    return json.dumps({
        "count": result.get("count", len(items)),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_subscribed_bangumi(type: str = "bangumi", follow_status: str = "all", pn: int = 1, ps: int = 15) -> str:
    """
    获取自己的追番 / 追剧列表

    Args:
        type: bangumi=番剧 drama=电视剧/纪录片，默认bangumi
        follow_status: all=全部 want=想看 watching=在看 watched=已看，默认all
        pn: 页码，默认1
        ps: 每页条数，默认15

    Returns:
        追番列表，每条含 season_id、标题、类型、总话数、是否完结、最新一话
    """
    cred = get_cred()
    u = user.User(uid=_get_self_uid(), credential=cred)
    type_map = {"bangumi": user.BangumiType.BANGUMI, "drama": user.BangumiType.DRAMA}
    status_map = {"all": user.BangumiFollowStatus.ALL, "want": user.BangumiFollowStatus.WANT,
                  "watching": user.BangumiFollowStatus.WATCHING, "watched": user.BangumiFollowStatus.WATCHED}
    result = await u.get_subscribed_bangumi(
        type_=type_map.get(type, user.BangumiType.BANGUMI),
        follow_status=status_map.get(follow_status, user.BangumiFollowStatus.ALL),
        pn=max(1, int(pn)), ps=max(1, min(int(ps), 50)),
    )
    items = []
    for item in (result.get("list", []) or []):
        new_ep = item.get("new_ep") or {}
        items.append({
            "season_id": item.get("season_id", 0),
            "media_id": item.get("media_id", 0),
            "title": item.get("title", ""),
            "season_type_name": item.get("season_type_name", ""),
            "total_count": item.get("total_count", 0),
            "is_finish": bool(item.get("is_finish", 0)),
            "is_started": bool(item.get("is_started", 0)),
            "new_ep": new_ep.get("index_show", ""),
            "badge": item.get("badge", ""),
        })
    return json.dumps({
        "total": result.get("total", 0),
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_followers(uid: int = 0, pn: int = 1, ps: int = 50, desc: bool = True) -> str:
    """
    获取用户的粉丝列表

    Args:
        uid: 用户UID，0表示自己，默认0
        pn: 页码，默认1
        ps: 每页条数，默认50，最大100
        desc: 是否倒序，默认True

    Returns:
        粉丝列表，每条含UID、昵称、签名、头像、关注时间、认证信息
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    u = user.User(uid=uid, credential=cred)
    result = await u.get_followers(pn=max(1, int(pn)), ps=max(1, min(int(ps), 100)), desc=desc)
    items = []
    for item in (result.get("list", []) or []):
        mt = item.get("mtime", 0)
        verify = item.get("official_verify") or {}
        items.append({
            "mid": item.get("mid", 0),
            "uname": item.get("uname", ""),
            "sign": item.get("sign", ""),
            "face": item.get("face", ""),
            "mtime": mt,
            "follow_date": datetime.fromtimestamp(mt).strftime("%Y-%m-%d %H:%M:%S") if isinstance(mt, int) and mt else "",
            "official_verify": verify.get("desc", ""),
            "vip_type": (item.get("vip") or {}).get("vipType", 0),
        })
    return json.dumps({
        "uid": uid,
        "page": pn,
        "total": result.get("total", 0),
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_self_info() -> str:
    """
    获取自己的账号信息（昵称、等级、硬币余额、关注/粉丝数、会员等）

    Returns:
        自己的资料：UID、昵称、性别、签名、等级、硬币、关注数、粉丝数、会员状态等
    """
    cred = get_cred()
    result = await user.get_self_info(credential=cred)
    vip = result.get("vip") or {}
    official = result.get("official") or {}
    jt = result.get("jointime", 0)
    return json.dumps({
        "mid": result.get("mid", 0),
        "name": result.get("name", ""),
        "sex": result.get("sex", ""),
        "sign": result.get("sign", ""),
        "level": result.get("level", 0),
        "coins": result.get("coins", 0),
        "follower": result.get("follower", 0),
        "following": result.get("following", 0),
        "face": result.get("face", ""),
        "jointime": datetime.fromtimestamp(jt).strftime("%Y-%m-%d") if isinstance(jt, int) and jt else "",
        "birthday": result.get("birthday", ""),
        "vip_type": vip.get("type", 0),
        "vip_status": vip.get("status", 0),
        "vip_due_date": vip.get("due_date", 0),
        "official_role": official.get("role", 0),
        "official_title": official.get("title", ""),
        "is_senior_member": bool(result.get("is_senior_member", 0)),
        "moral": result.get("moral", 0),
        "rank": result.get("rank", 0),
    }, ensure_ascii=False)


@mcp.tool()
async def bili_coin_balance() -> str:
    """
    获取自己的硬币余额

    Returns:
        硬币数量（整数）
    """
    cred = get_cred()
    coins = await user.get_self_coins(credential=cred)
    return json.dumps({"coins": coins}, ensure_ascii=False)


@mcp.tool()
async def bili_special_followings(pn: int = 1, ps: int = 50) -> str:
    """
    获取自己的特别关注列表

    Args:
        pn: 页码，默认1
        ps: 每页条数，默认50

    Returns:
        特别关注列表，每条含UID、昵称、签名、头像
    """
    cred = get_cred()
    result = await user.get_self_special_followings(credential=cred, pn=max(1, int(pn)), ps=max(1, min(int(ps), 50)))
    raw = result if isinstance(result, list) else (result.get("list", []) or [])
    items = []
    for item in raw:
        items.append({
            "mid": item.get("mid", 0),
            "uname": item.get("uname", ""),
            "sign": item.get("sign", ""),
            "face": item.get("face", ""),
        })
    return json.dumps({
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_whisper_followings(pn: int = 1, ps: int = 50) -> str:
    """
    获取自己的悄悄关注列表

    Args:
        pn: 页码，默认1
        ps: 每页条数，默认50

    Returns:
        悄悄关注列表，每条含UID、昵称、签名、头像
    """
    cred = get_cred()
    result = await user.get_self_whisper_followings(credential=cred, pn=max(1, int(pn)), ps=max(1, min(int(ps), 50)))
    raw = result if isinstance(result, list) else (result.get("list", []) or [])
    items = []
    for item in raw:
        items.append({
            "mid": item.get("mid", 0),
            "uname": item.get("uname", ""),
            "sign": item.get("sign", ""),
            "face": item.get("face", ""),
        })
    return json.dumps({
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_my_dynamics(offset: str = "") -> str:
    """
    获取自己的动态列表

    Args:
        offset: 翻页偏移量，传上一页返回的 offset 可取更早的动态，空表示从最新开始

    Returns:
        动态列表，每条含动态ID、类型、发布时间、文字内容、关联视频（标题/BV号）
    """
    cred = get_cred()
    u = user.User(uid=_get_self_uid(), credential=cred)
    result = await u.get_dynamics_new(offset=offset)
    items = []
    for item in (result.get("items", []) or []):
        modules = item.get("modules") or {}
        author = modules.get("module_author") or {}
        dyn = modules.get("module_dynamic") or {}
        desc = dyn.get("desc") or {}
        major = dyn.get("major") or {}
        archive = major.get("archive") or {}
        pub_ts = author.get("pub_ts", 0)
        items.append({
            "id": item.get("id_str", ""),
            "type": item.get("type", ""),
            "pub_time": datetime.fromtimestamp(pub_ts).strftime("%Y-%m-%d %H:%M:%S") if isinstance(pub_ts, int) and pub_ts else author.get("pub_time", ""),
            "text": desc.get("text", ""),
            "video_title": archive.get("title", ""),
            "bvid": archive.get("bvid", ""),
        })
    return json.dumps({
        "count": len(items),
        "has_more": bool(result.get("has_more", False)),
        "offset": result.get("offset", ""),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_user_medals(uid: int = 0) -> str:
    """
    获取用户的粉丝勋章列表（能看出支持了哪些 UP 主）

    Args:
        uid: 用户UID，0表示自己，默认0

    Returns:
        粉丝勋章列表，每条含勋章名、等级、所属UP主、是否佩戴、亲密度
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    u = user.User(uid=uid, credential=cred)
    result = await u.get_user_medal()
    items = []
    for item in (result.get("list", []) or []):
        mi = item.get("medal_info") or {}
        items.append({
            "medal_name": mi.get("medal_name", ""),
            "level": mi.get("level", 0),
            "target_name": item.get("target_name", ""),
            "target_id": mi.get("target_id", 0),
            "wearing": bool(mi.get("wearing_status", 0)),
            "intimacy": mi.get("intimacy", 0),
            "next_intimacy": mi.get("next_intimacy", 0),
        })
    return json.dumps({
        "uid": uid,
        "count": result.get("count", len(items)),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_black_list(pn: int = 1, ps: int = 20) -> str:
    """
    获取自己的黑名单列表

    Args:
        pn: 页码，默认1
        ps: 每页条数，默认20

    Returns:
        黑名单列表，每条含UID、昵称、签名、拉黑时间
    """
    cred = get_cred()
    api = {"url": "https://api.bilibili.com/x/relation/blacks", "method": "GET", "verify": True}
    result = await Api(**api, credential=cred).update_params(pn=max(1, int(pn)), ps=max(1, min(int(ps), 50))).result
    items = []
    for item in (result.get("list", []) or []):
        mt = item.get("mtime", 0)
        items.append({
            "mid": item.get("mid", 0),
            "uname": item.get("uname", ""),
            "sign": item.get("sign", ""),
            "face": item.get("face", ""),
            "mtime": mt,
            "date": datetime.fromtimestamp(mt).strftime("%Y-%m-%d %H:%M:%S") if isinstance(mt, int) and mt else "",
        })
    return json.dumps({
        "total": result.get("total", 0),
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_fav_tags(pn: int = 1, ps: int = 20) -> str:
    """
    获取自己的收藏夹标签列表

    Args:
        pn: 页码，默认1
        ps: 每页条数，默认20

    Returns:
        收藏夹标签列表，每条含标签名、收藏数
    """
    cred = get_cred()
    u = user.User(uid=_get_self_uid(), credential=cred)
    result = await u.get_user_fav_tag(pn=max(1, int(pn)), ps=max(1, min(int(ps), 50)))
    items = []
    for tag in (result.get("tags", []) or []):
        items.append({
            "name": tag.get("name", ""),
            "count": tag.get("count", 0),
            "tip": tag.get("tip", ""),
        })
    return json.dumps({
        "total": result.get("total", 0),
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_channel_list(pn: int = 1, ps: int = 20) -> str:
    """
    获取自己的合集 / 视频列表（自建的合集与系列）

    Args:
        pn: 页码，默认1
        ps: 每页条数，默认20

    Returns:
        合集列表（seasons）和系列列表（series），每条含名称、视频数、创建时间
    """
    cred = get_cred()
    u = user.User(uid=_get_self_uid(), credential=cred)
    result = await u.get_channel_list(pn=max(1, int(pn)), ps=max(1, min(int(ps), 20)))
    il = result.get("items_lists") or {}
    page = il.get("page") or {}
    seasons = []
    for s in (il.get("seasons_list", []) or []):
        seasons.append({
            "season_id": s.get("season_id", 0),
            "name": s.get("name", ""),
            "total": s.get("total", 0),
            "cover": s.get("cover", ""),
        })
    series = []
    for s in (il.get("series_list", []) or []):
        series.append({
            "series_id": s.get("series_id", 0),
            "name": s.get("name", ""),
            "total": s.get("total", 0),
            "cover": s.get("cover", ""),
        })
    return json.dumps({
        "total": page.get("total", 0),
        "seasons": seasons,
        "series": series,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_my_articles(pn: int = 1, ps: int = 30, order: str = "pubdate") -> str:
    """
    获取自己投稿的专栏文章列表

    Args:
        pn: 页码，默认1
        ps: 每页条数，默认30
        order: pubdate=最新 favorite=最多收藏 view=最多阅读，默认pubdate

    Returns:
        专栏文章列表，每条含文章ID、标题、发布时间、阅读量
    """
    cred = get_cred()
    u = user.User(uid=_get_self_uid(), credential=cred)
    order_map = {"pubdate": user.ArticleOrder.PUBDATE, "favorite": user.ArticleOrder.FAVORITE, "view": user.ArticleOrder.VIEW}
    result = await u.get_articles(pn=max(1, int(pn)), order=order_map.get(order, user.ArticleOrder.PUBDATE), ps=max(1, min(int(ps), 30)))
    raw = result.get("articles") or result.get("list") or []
    items = []
    for item in raw:
        ct = item.get("ctime", 0)
        items.append({
            "id": item.get("id", 0),
            "title": item.get("title", ""),
            "ctime": datetime.fromtimestamp(ct).strftime("%Y-%m-%d %H:%M:%S") if isinstance(ct, int) and ct else "",
            "view": (item.get("stats") or {}).get("view", 0),
        })
    return json.dumps({
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_my_article_lists(order: str = "latest") -> str:
    """
    获取自己创建的专栏文集列表

    Args:
        order: latest=最新 view=最多阅读，默认latest

    Returns:
        文集列表，每条含文集ID、名称、文章数、创建时间
    """
    cred = get_cred()
    u = user.User(uid=_get_self_uid(), credential=cred)
    order_map = {"latest": user.ArticleListOrder.LATEST, "view": user.ArticleListOrder.VIEW}
    result = await u.get_article_list(order=order_map.get(order, user.ArticleListOrder.LATEST))
    items = []
    for item in (result.get("lists", []) or []):
        ct = item.get("ctime", 0)
        items.append({
            "id": item.get("id", 0),
            "name": item.get("name", ""),
            "articles_count": item.get("articles_count", 0),
            "ctime": datetime.fromtimestamp(ct).strftime("%Y-%m-%d %H:%M:%S") if isinstance(ct, int) and ct else "",
        })
    return json.dumps({
        "total": result.get("total", 0),
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_my_opus(type: str = "all", offset: str = "") -> str:
    """
    获取自己发布的图文列表

    Args:
        type: all=全部 article=专栏图文 dynamic=动态图文，默认all
        offset: 翻页偏移量，传上一页返回的 offset 可取更早的图文，空表示从最新开始

    Returns:
        图文列表，每条含图文ID、标题、发布时间
    """
    cred = get_cred()
    u = user.User(uid=_get_self_uid(), credential=cred)
    type_map = {"all": user.OpusType.ALL, "article": user.OpusType.ARTICLE, "dynamic": user.OpusType.DYNAMIC}
    result = await u.get_opus(type_=type_map.get(type, user.OpusType.ALL), offset=offset)
    items = []
    for item in (result.get("items", []) or []):
        items.append({
            "id": item.get("id_str", ""),
            "title": (item.get("title") or ""),
            "pub_time": (item.get("modules") or {}).get("module_author", {}).get("pub_time", ""),
        })
    return json.dumps({
        "count": len(items),
        "has_more": bool(result.get("has_more", False)),
        "offset": result.get("offset", ""),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_my_audios(pn: int = 1, ps: int = 30, order: str = "pubdate") -> str:
    """
    获取自己投稿的音频列表

    Args:
        pn: 页码，默认1
        ps: 每页条数，默认30
        order: pubdate=最新 view=最多播放 favorite=最多收藏，默认pubdate

    Returns:
        音频列表，每条含音频ID、标题、发布时间、播放量
    """
    cred = get_cred()
    u = user.User(uid=_get_self_uid(), credential=cred)
    order_map = {"pubdate": user.AudioOrder.PUBDATE, "view": user.AudioOrder.VIEW, "favorite": user.AudioOrder.FAVORITE}
    result = await u.get_audios(order=order_map.get(order, user.AudioOrder.PUBDATE), pn=max(1, int(pn)), ps=max(1, min(int(ps), 30)))
    items = []
    for item in (result.get("data", []) or []):
        ct = item.get("ctime", 0)
        items.append({
            "id": item.get("id", 0),
            "title": item.get("title", ""),
            "ctime": datetime.fromtimestamp(ct).strftime("%Y-%m-%d %H:%M:%S") if isinstance(ct, int) and ct else "",
            "play": item.get("play", 0),
        })
    return json.dumps({
        "total": result.get("totalSize", 0),
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_my_album(biz: str = "all", pn: int = 1, ps: int = 30) -> str:
    """
    获取自己投稿的相簿列表

    Args:
        biz: all=全部 draw=绘画 photo=摄影 daily=日常，默认all
        pn: 页码，默认1
        ps: 每页条数，默认30

    Returns:
        相簿列表，每条含相簿ID、标题、发布时间
    """
    cred = get_cred()
    u = user.User(uid=_get_self_uid(), credential=cred)
    biz_map = {"all": user.AlbumType.ALL, "draw": user.AlbumType.DRAW, "photo": user.AlbumType.PHOTO, "daily": user.AlbumType.DAILY}
    result = await u.get_album(biz=biz_map.get(biz, user.AlbumType.ALL), page_num=max(1, int(pn)), page_size=max(1, min(int(ps), 30)))
    items = []
    for item in (result.get("items", []) or []):
        ct = item.get("ctime", 0)
        items.append({
            "id": item.get("id", 0),
            "title": item.get("title", ""),
            "ctime": datetime.fromtimestamp(ct).strftime("%Y-%m-%d %H:%M:%S") if isinstance(ct, int) and ct else "",
        })
    return json.dumps({
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_relation_info(uid: int = 0) -> str:
    """
    获取用户的关注 / 粉丝 / 黑名单 / 悄悄关注数量

    Args:
        uid: 用户UID，0表示自己，默认0

    Returns:
        关注数、粉丝数、黑名单数、悄悄关注数
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    u = user.User(uid=uid, credential=cred)
    result = await u.get_relation_info()
    return json.dumps({
        "mid": result.get("mid", uid),
        "following": result.get("following", 0),
        "follower": result.get("follower", 0),
        "black": result.get("black", 0),
        "whisper": result.get("whisper", 0),
    }, ensure_ascii=False)


@mcp.tool()
async def bili_up_stat(uid: int = 0) -> str:
    """
    获取用户的 UP 主数据（稿件播放量、专栏阅读量、获赞数）

    Args:
        uid: 用户UID，0表示自己，默认0

    Returns:
        稿件播放量、专栏阅读量、获赞数
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    u = user.User(uid=uid, credential=cred)
    result = await u.get_up_stat()
    archive = result.get("archive") or {}
    article = result.get("article") or {}
    return json.dumps({
        "video_view": archive.get("view", 0),
        "article_view": article.get("view", 0),
        "likes": result.get("likes", 0),
    }, ensure_ascii=False)


@mcp.tool()
async def bili_overview_stat(uid: int = 0) -> str:
    """
    获取用户的数据总览（视频、番剧、影视、收藏夹、专栏等各项数量）

    Args:
        uid: 用户UID，0表示自己，默认0

    Returns:
        各项内容的数量总览
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    u = user.User(uid=uid, credential=cred)
    result = await u.get_overview_stat()
    fav = result.get("favourite") or {}
    channel = result.get("channel") or {}
    return json.dumps({
        "video": result.get("video", 0),
        "bangumi": result.get("bangumi", 0),
        "cinema": result.get("cinema", 0),
        "article": result.get("article", 0),
        "opus": result.get("opus", 0),
        "audio": result.get("audio", 0),
        "album": result.get("album", 0),
        "playlist": result.get("playlist", 0),
        "tag": result.get("tag", 0),
        "pugv": result.get("pugv", 0),
        "season_num": result.get("season_num", 0),
        "favourite_master": fav.get("master", 0),
        "favourite_guest": fav.get("guest", 0),
        "channel_master": channel.get("master", 0),
        "channel_guest": channel.get("guest", 0),
    }, ensure_ascii=False)


@mcp.tool()
async def bili_space_notice(uid: int = 0) -> str:
    """
    获取用户的空间公告

    Args:
        uid: 用户UID，0表示自己，默认0

    Returns:
        空间公告文本（没有公告时为空字符串）
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    u = user.User(uid=uid, credential=cred)
    result = await u.get_space_notice()
    return json.dumps({"notice": result if isinstance(result, str) else ""}, ensure_ascii=False)


@mcp.tool()
async def bili_my_courses(uid: int = 0) -> str:
    """
    获取自己的课程列表（B站课堂已购 / 拥有的课程）

    Args:
        uid: 用户UID，0表示自己，默认0

    Returns:
        课程列表，每条含课程ID、标题、封面
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    u = user.User(uid=uid, credential=cred)
    result = await u.get_cheese()
    items = []
    for item in (result.get("items", []) or []):
        items.append({
            "id": item.get("id", 0),
            "title": item.get("title", ""),
            "cover": item.get("cover", ""),
        })
    page = result.get("page") or {}
    return json.dumps({
        "total": page.get("total", 0),
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)

@mcp.tool()
async def bili_liked_videos(uid: int = 0) -> str:
    """
    获取用户的点赞视频列表

    注意：旧接口 x/space/like/video/list 已被 B 站下掉（404），现用接口为
    x/space/like/video（2026-12-05 实测可用）。该接口只返回最近 20 条点赞视频，
    单页、无分页参数、无总数。

    Args:
        uid: 用户UID，0表示自己，默认0

    Returns:
        点赞视频列表（最近 20 条），每条含标题、BV号、作者、分区、发布时间、
        时长、播放量、点赞数
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    api = {"url": "https://api.bilibili.com/x/space/like/video", "method": "GET", "verify": True}
    result = await Api(**api, credential=cred).update_params(vmid=uid).result
    if isinstance(result, dict):
        raw_list = result.get("list", []) or []
    elif isinstance(result, list):
        raw_list = result
    else:
        raw_list = []
    items = []
    for item in raw_list:
        owner = item.get("owner") or {}
        stat = item.get("stat") or {}
        items.append({
            "title": item.get("title", ""),
            "bvid": item.get("bvid", ""),
            "aid": item.get("aid", 0),
            "author_name": owner.get("name", ""),
            "author_mid": owner.get("mid", 0),
            "tname": item.get("tname", ""),
            "pubdate": item.get("pubdate", 0),
            "view": stat.get("view", 0),
            "like": stat.get("like", 0),
            "duration": item.get("duration", 0),
            "desc": item.get("desc", ""),
        })
    return json.dumps({
        "count": len(items),
        "items": items,
    }, ensure_ascii=False)


# ========== 个人数据工具（第三批）==========
# 5 个个人数据工具。接口都是当前有效的；对没有相应数据的账号，
# 接口会返回空或结构化错误码（例如没有置顶视频、未开通充电、没有预约、
# 没开过直播间、粉丝排行榜为空），工具把这些当作正常结果返回
# （available=false + code/message），而不是让它变成报错。
# 全部只读。


@mcp.tool()
async def bili_top_videos(uid: int = 0) -> str:
    """
    获取用户的置顶视频

    接口 x/space/top/arc（当前有效）。如果用户没有置顶过视频，接口返回
    结构化错误 53016“没有置顶视频”，工具会正常返回这个状态（available=false），
    不是工具坏了。

    Args:
        uid: 用户UID，0表示自己，默认0

    Returns:
        置顶视频列表；没有置顶视频时返回 available=false 和错误码 53016
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    u = user.User(uid=uid, credential=cred)
    try:
        result = await u.get_top_videos()
    except ResponseCodeException as e:
        return json.dumps({
            "available": False,
            "code": e.code,
            "message": e.msg,
            "videos": [],
        }, ensure_ascii=False)
    if isinstance(result, dict):
        videos = result.get("list", []) or []
    elif isinstance(result, list):
        videos = result
    else:
        videos = []
    return json.dumps({
        "available": True,
        "count": len(videos),
        "videos": videos,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_elec_monthly(uid: int = 0) -> str:
    """
    获取用户的充电月度数据（充电公示信息）

    接口 x/ugcpay-rank/elec/month/up（当前有效）。如果 UP 主未开通充电，
    接口返回结构化错误 88214“up主未开通充电”，工具会正常返回这个状态
    （available=false），不是工具坏了。

    Args:
        uid: 用户UID，0表示自己，默认0

    Returns:
        充电月度数据；未开通充电时返回 available=false 和错误码 88214
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    u = user.User(uid=uid, credential=cred)
    try:
        result = await u.get_elec_user_monthly()
    except ResponseCodeException as e:
        return json.dumps({
            "available": False,
            "code": e.code,
            "message": e.msg,
        }, ensure_ascii=False)
    if not isinstance(result, dict):
        result = {"data": result}
    result = dict(result)
    result["available"] = True
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def bili_top_followers(uid: int = 0, since: int = 0) -> str:
    """
    获取用户的粉丝排行榜（热门粉丝）

    接口 member.bilibili.com/x/web/data/fan（当前有效）。返回粉丝汇总数据
    和各排行榜（动态活跃、视频活跃、播放量、勋章）。粉丝少或没有粉丝活跃
    数据时，各排行榜为 null，这是正常的。

    Args:
        uid: 用户UID，0表示自己，默认0
        since: 开始时间（毫秒时间戳），0表示不限制，默认0

    Returns:
        粉丝汇总（summary，含粉丝总数 total）和各排行榜（rank_list、rank_medal）
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    u = user.User(uid=uid, credential=cred)
    try:
        result = await u.top_followers(since=since if since else None)
    except ResponseCodeException as e:
        return json.dumps({
            "available": False,
            "code": e.code,
            "message": e.msg,
        }, ensure_ascii=False)
    if not isinstance(result, dict):
        result = {"data": result}
    result = dict(result)
    result["available"] = True
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def bili_space_reservation(uid: int = 0) -> str:
    """
    获取用户的空间预约

    接口 x/space/reservation（当前有效）。没有预约时接口返回 null，
    工具会正常返回这个状态（has_reservation=false），不是工具坏了。

    Args:
        uid: 用户UID，0表示自己，默认0

    Returns:
        空间预约数据；没有预约时返回 reservation=null 和 has_reservation=false
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    u = user.User(uid=uid, credential=cred)
    try:
        result = await u.get_reservation()
    except ResponseCodeException as e:
        return json.dumps({
            "available": False,
            "code": e.code,
            "message": e.msg,
            "reservation": None,
            "has_reservation": False,
        }, ensure_ascii=False)
    return json.dumps({
        "available": True,
        "reservation": result,
        "has_reservation": result is not None,
    }, ensure_ascii=False)


@mcp.tool()
async def bili_live_room_info(uid: int = 0) -> str:
    """
    获取用户的直播间信息

    接口 x/space/wbi/acc/info（当前有效）。返回用户的完整空间信息，
    其中 live_room 字段是直播间信息。没开过直播间的用户 live_room 为
    null，这是正常的。其余字段（等级、硬币、粉丝勋章等）和 bili_self_info /
    bili_user_info 有重复。

    Args:
        uid: 用户UID，0表示自己，默认0

    Returns:
        用户的完整空间信息原样，含 live_room 字段和 has_live_room 标记
    """
    cred = get_cred()
    if uid == 0:
        uid = _get_self_uid()
    u = user.User(uid=uid, credential=cred)
    try:
        result = await u.get_live_info()
    except ResponseCodeException as e:
        return json.dumps({
            "available": False,
            "code": e.code,
            "message": e.msg,
        }, ensure_ascii=False)
    if not isinstance(result, dict):
        result = {"data": result}
    result = dict(result)
    result["available"] = True
    result["has_live_room"] = result.get("live_room") is not None
    if result.get("live_room") is None:
        result["note"] = "live_room 为 null：该用户没开过直播间"
    return json.dumps(result, ensure_ascii=False)

# ========== 启动 ==========

if __name__ == "__main__":
    mcp.run(transport="stdio")