import logging
import datetime
import json
import db
import crud
import ai
from config import settings

logger = logging.getLogger(__name__)

def run_maintenance_for_feed(feed_id: int) -> list[dict]:
    """
    Run daily maintenance for a single feed: scan uncategorized entries,
    cluster them, and promote recurring topics to formal categories.
    Returns a list of created categories and moved entry counts.
    """
    promote_threshold = settings.promote_threshold
    logger.info(f"Running maintenance for feed {feed_id} (threshold={promote_threshold})")
    
    with db.get_db() as conn:
        feed = crud.get_feed_by_id(conn, feed_id)
        if not feed or not feed["enabled"] or not feed["need_classification"]:
            return []
            
        recent_uncategorized = crud.get_recent_uncategorized_entries(conn, feed_id, days=14)
        
    results = []
    if recent_uncategorized:
        logger.info(f"Found {len(recent_uncategorized)} recent uncategorized entries for feed {feed_id}")
        
        # Format entries for AI
        entries_list = [{"id": row["id"], "title": row["title"]} for row in recent_uncategorized]
        
        # Call AI to identify clusters/topics
        promotions = ai.identify_promotable_topics(entries_list, promote_threshold)
        
        if not promotions:
            logger.info(f"AI identified no topics for promotion for feed {feed_id}")
        else:
            for promo in promotions:
                category_name = promo.get("category_name", "").strip()
                entry_ids = promo.get("entry_ids", [])
                
                if not category_name or category_name == "未归类" or not entry_ids:
                    continue
                    
                # Ensure entry_ids is a list of ints and actually belong to the recent list
                valid_ids = []
                allowed_ids = {item["id"] for item in entries_list}
                for eid in entry_ids:
                    try:
                        int_id = int(eid)
                        if int_id in allowed_ids:
                            valid_ids.append(int_id)
                    except (ValueError, TypeError):
                        continue
                        
                if len(valid_ids) < promote_threshold:
                    logger.info(f"Skipping promotion of '{category_name}' because valid entry count ({len(valid_ids)}) is below threshold ({promote_threshold})")
                    continue
                    
                logger.info(f"Promoting category '{category_name}' with {len(valid_ids)} entries for feed {feed_id}")
                
                # Save to DB and move entries
                with db.get_db() as conn:
                    cursor = conn.cursor()
                    # Check if category exists
                    cursor.execute("SELECT id FROM categories WHERE feed_id = ? AND name = ?", (feed_id, category_name))
                    row = cursor.fetchone()
                    if row:
                        category_id = row["id"]
                    else:
                        now_str = datetime.datetime.now(datetime.timezone.utc).isoformat()
                        cursor.execute(
                            "INSERT INTO categories (feed_id, name, is_default, created_at) VALUES (?, ?, 0, ?)",
                            (feed_id, category_name, now_str)
                        )
                        category_id = cursor.lastrowid
                        
                    moved = crud.move_entries_to_category(conn, valid_ids, category_id)
                    
                results.append({
                    "category_name": category_name,
                    "category_id": category_id,
                    "moved_count": moved
                })
    else:
        logger.info(f"No recent uncategorized entries for feed {feed_id}")
        
    try:
        merge_duplicate_categories(feed_id)
    except Exception as me:
        logger.error(f"Failed to merge duplicate categories for feed {feed_id}: {me}", exc_info=True)

    try:
        retire_stale_categories(feed_id)
    except Exception as re_err:
        logger.error(f"Failed to retire stale categories for feed {feed_id}: {re_err}", exc_info=True)
        
    try:
        clean_empty_categories(feed_id)
    except Exception as ce:
        logger.error(f"Failed to clean empty categories for feed {feed_id}: {ce}", exc_info=True)
        
    return results

def merge_duplicate_categories(feed_id: int):
    """
    Find duplicate categories for a feed, merge their entries, and delete the duplicate categories.
    """
    logger.info(f"Checking for duplicate categories to merge for feed {feed_id}")
    with db.get_db() as conn:
        cursor = conn.cursor()
        # Get all custom categories (not "未归类") for this feed
        cursor.execute("SELECT id, name FROM categories WHERE feed_id = ? AND is_default = 0", (feed_id,))
        rows = cursor.fetchall()
        
    if len(rows) < 2:
        return
        
    cat_map = {row["name"]: row["id"] for row in rows}
    category_names = list(cat_map.keys())
    
    merges = ai.identify_duplicate_categories(category_names)
    if not merges:
        return
        
    for merge in merges:
        source_name = merge.get("source", "").strip()
        target_name = merge.get("target", "").strip()
        
        if source_name in cat_map and target_name in cat_map:
            source_id = cat_map[source_name]
            target_id = cat_map[target_name]
            
            if source_id == target_id:
                continue
                
            logger.info(f"Merging category '{source_name}' (id={source_id}) into '{target_name}' (id={target_id}) for feed {feed_id}")
            with db.get_db() as conn:
                cursor = conn.cursor()
                # 1. Update entries to new category
                cursor.execute("UPDATE entries SET category_id = ? WHERE category_id = ?", (target_id, source_id))
                # 2. Delete source category
                cursor.execute("DELETE FROM categories WHERE id = ?", (source_id,))
                conn.commit()
                
            # Update local map to reflect the deletion
            del cat_map[source_name]

def retire_stale_categories(feed_id: int):
    """
    Retire inactive/outdated niche categories (older than 14 days)
    and merge their entries into the closest evergreen category via AI.
    """
    logger.info(f"Checking stale categories to retire for feed {feed_id}")
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_str = now_utc.isoformat()
    cutoff_14d = (now_utc - datetime.timedelta(days=14)).isoformat()
    cutoff_7d = (now_utc - datetime.timedelta(days=7)).isoformat()

    with db.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT c.id, c.name, COALESCE(c.created_at, '') as created_at,
                   SUM(CASE WHEN e.fetched_at >= ? THEN 1 ELSE 0 END) as d14,
                   SUM(CASE WHEN e.fetched_at >= ? THEN 1 ELSE 0 END) as d7
            FROM categories c
            LEFT JOIN entries e ON e.category_id = c.id
            WHERE c.feed_id = ? AND c.is_default = 0
            GROUP BY c.id
        """, (cutoff_14d, cutoff_7d, feed_id))
        rows = cursor.fetchall()
        default_cat_id = crud.get_default_category(conn, feed_id)

    if len(rows) <= 3:
        return

    stats = []
    total_14d = 0
    for r in rows:
        d14 = r["d14"] or 0
        d7 = r["d7"] or 0
        created_at = r["created_at"] or ""
        total_14d += d14
        stats.append({
            "id": r["id"],
            "name": r["name"],
            "created_at": created_at,
            "d14": d14,
            "d7": d7,
            "is_old": bool(created_at and created_at < cutoff_14d),
            "retire": False,
        })

    keep_count = len(stats)
    for s in stats:
        if not s["is_old"]:
            continue
        is_abs_low = s["d14"] < 3 or (s["d7"] == 0 and s["d14"] < 12)
        is_rel_low = total_14d >= 100 and s["d14"] < 15 and (s["d14"] / total_14d) < 0.01
        if (is_abs_low or is_rel_low) and keep_count > 3:
            s["retire"] = True
            keep_count -= 1

    max_evergreen = 12
    if keep_count > max_evergreen:
        excess = [s for s in stats if not s["retire"] and s["is_old"]]
        excess.sort(key=lambda x: x["d14"])
        for s in excess:
            if keep_count <= max_evergreen:
                break
            s["retire"] = True
            keep_count -= 1

    stale_list = [s for s in stats if s["retire"]]
    evergreen_list = [s for s in stats if not s["retire"]]
    if not stale_list or not evergreen_list:
        return

    evergreen_names = [s["name"] for s in evergreen_list]
    evergreen_map = {s["name"]: s["id"] for s in evergreen_list}
    evergreen_lower = {s["name"].lower(): s["id"] for s in evergreen_list}
    stale_names = [s["name"] for s in stale_list]

    mappings = ai.map_stale_categories_to_evergreen(stale_names, evergreen_names)
    target_by_source = {
        m.get("source", "").strip(): m.get("target", "").strip()
        for m in mappings if m.get("source") and m.get("target")
    }

    with db.get_db() as conn:
        cursor = conn.cursor()
        for s in stale_list:
            tgt_name = target_by_source.get(s["name"], "")
            target_id = default_cat_id
            target_label = "未归类"
            if tgt_name and tgt_name != "未归类":
                if tgt_name in evergreen_map:
                    target_id = evergreen_map[tgt_name]
                    target_label = tgt_name
                elif tgt_name.lower() in evergreen_lower:
                    target_id = evergreen_lower[tgt_name.lower()]
                    target_label = tgt_name

            logger.info(
                f"Retiring stale category '{s['name']}' (id={s['id']}, d14={s['d14']}, d7={s['d7']}) "
                f"-> merging into '{target_label}' (id={target_id}) for feed {feed_id}"
            )
            cursor.execute(
                "UPDATE entries SET category_id = ?, classified_at = COALESCE(classified_at, ?) WHERE category_id = ?",
                (target_id, now_str, s["id"])
            )
            cursor.execute("DELETE FROM categories WHERE id = ?", (s["id"],))
        conn.commit()

def clean_empty_categories(feed_id: int):
    """
    Delete custom categories for a feed that have zero entries.
    """
    logger.info(f"Cleaning up empty categories for feed {feed_id}")
    with db.get_db() as conn:
        cursor = conn.cursor()
        # Find custom categories with their entry counts
        cursor.execute("""
            SELECT c.id, c.name, COUNT(e.id) as entry_count
            FROM categories c
            LEFT JOIN entries e ON e.category_id = c.id
            WHERE c.feed_id = ? AND c.is_default = 0
            GROUP BY c.id
        """, (feed_id,))
        rows = cursor.fetchall()
        
        for row in rows:
            if row["entry_count"] == 0:
                logger.info(f"Deleting empty category '{row['name']}' (id={row['id']}) for feed {feed_id}")
                cursor.execute("DELETE FROM categories WHERE id = ?", (row["id"],))
                
        conn.commit()

def build_user_interest_profile():
    """
    聚合近 30 天所有订阅源的 engagement 数据，
    通过 LLM 提炼全局兴趣画像，写入 user_interests 表。
    """
    # 检查功能开关，未开启则跳过
    if not settings.interest_profile_enabled:
        logger.info("Reading profile function is disabled. Skipping LLM interest profile builder.")
        return

    logger.info("Building user interest profile...")
    
    with db.get_db() as conn:
        rows = conn.execute("""
            SELECT
                e.id AS entry_id,
                e.title,
                e.attention AS ai_attention,
                e.published_at,
                f.title AS feed_name,
                g.active_dwell_ms,
                g.scrolled_pct,
                g.scrolled_to_bottom,
                g.opened_original,
                g.favorited,
                g.manual_bump
            FROM entries e
            JOIN engagement g ON g.entry_id = e.id
            JOIN feeds f ON f.id = e.feed_id
            WHERE e.fetched_at > datetime('now', '-30 days')
              AND g.opened = 1
        """).fetchall()

    # 如果 opened 参与数据不足，从近期抓取的文章中获取替代数据，确保任何情况下都能生成画像
    if len(rows) < 5:
        with db.get_db() as conn:
            fallback_rows = conn.execute("""
                SELECT
                    e.id AS entry_id,
                    e.title,
                    0 AS ai_attention,
                    e.published_at,
                    f.title AS feed_name,
                    60000 AS active_dwell_ms,
                    0.8 AS scrolled_pct,
                    1 AS scrolled_to_bottom,
                    0 AS opened_original,
                    0 AS favorited,
                    'read' AS manual_bump
                FROM entries e
                JOIN feeds f ON f.id = e.feed_id
                ORDER BY e.fetched_at DESC
                LIMIT 50
            """).fetchall()
            if fallback_rows:
                rows = fallback_rows

    if not rows:
        logger.info("No entries found at all. Skipping LLM interest profile builder.")
        return

    # 计算参与度得分
    def engagement_score(row):
        score = 0
        manual_bump = row['manual_bump'] if row['manual_bump'] else ''
        if manual_bump == 'read':   score += 5
        if manual_bump == 'glance': score -= 3
        if row['favorited']:               score += 4
        if row['opened_original']:         score += 3
        if row['scrolled_to_bottom']:      score += 2
        
        dwell = row['active_dwell_ms'] or 0
        scrolled = row['scrolled_pct'] or 0.0
        
        score += min(dwell / 60000.0, 2.0)
        score += scrolled * 1.5
        return score

    scored = [(engagement_score(r), r) for r in rows]
    scored.sort(key=lambda x: x[0], reverse=True)

    high = [r for s, r in scored if s >= 4]
    low  = [r for s, r in scored if s <= 0]
    if not high and scored:
        high = [r for s, r in scored[:10]]

    # 取标题列表（各最多 80 条，避免 prompt 过长）
    high_titles = [f"[{r['feed_name']}] {r['title']}" for r in high[:80]]
    low_titles  = [f"[{r['feed_name']}] {r['title']}" for r in low[:80]]

    import datetime
    day_ordinal = datetime.date.today().timetuple().tm_yday
    
    personas = [
        {"name": "奥斯卡·王尔德 (Oscar Wilde)", "signature": "--- 0sc4r W1LD3", "style": "唯美悖论、傲娇冷艳：“一个人摆脱无知的唯一方式，就是用机器的智慧来替代自己的思考...”"},
        {"name": "鲁迅", "signature": "--- 鲁-fast", "style": "冷嘲热讽、看客批判的白话杂文风：“我向来是不惮以最坏的恶意，来推测茧房里的读者的...”"},
        {"name": "亚瑟·叔本华 (Arthur Schopenhauer)", "signature": "--- 5ch0p3nh4u3r", "style": "极致厌世、悲观冷酷的哲理分析：“平庸的人思考如何消磨时间，你却葬送在资讯废纸堆里...”"},
        {"name": "乔治·奥威尔 (George Orwell)", "signature": "--- 0rw3ll-1984", "style": "反乌托邦、算法监控与茧房控制讽刺：“在算法统治的时代，茧房即是真理，同质即是自由...”"},
        {"name": "王朔", "signature": "--- 王-sure", "style": "京味顽主、痞子文学、玩世不恭：“玩的就是心跳！天天抱着这几块料当宝贝看，装什么深刻呢？”"},
        {"name": "王小波", "signature": "--- Wavelet.王", "style": "特立独行、浪漫自嘲、一只特立独行的猪视角：“生活就是个缓慢受锤的过程，而你被锤的方式就是按时被资讯驯养...”"},
        {"name": "萧伯纳 (George Bernard Shaw)", "signature": "--- 别管哪的-削", "style": "剧作家毒舌、冷酷犀利、幽默刺痛：“人生有两大悲剧，一个是得不到，另一个是得到了这些无聊资讯...”"},
        {"name": "尼采 (Friedrich Nietzsche)", "signature": "--- 尼爱采不采", "style": "狂人警句、深渊凝视、酒神反叛：“当你在深渊里刷着新闻，深渊也在刷着你。这些真理你爱采不采...”"},
        {"name": "马克·吐温 (Mark Twain)", "signature": "--- mark 臀", "style": "美式下三路粗鄙狂放幽默、接地气爆讽：“这满屏的资讯就像老牛仔擦过屁股的草纸，又臭又硬...”"},
        {"name": "老舍", "signature": "--- 老被夺舍", "style": "京味卖惨幽默、自嘲辛酸、骆驼祥子式自嘲：“这日子没法过了！我这脑瓜子天天被这几样新闻轮番夺舍...”"}
    ]
    
    current_persona = personas[day_ordinal % len(personas)]

    prompt = f"""你是一个用户阅读行为分析助手。以下是某用户近30天的RSS阅读记录。

## 用户高度关注的文章（长时间阅读、滚动到底、收藏、查看原文、手动提升注意力）
{chr(10).join('- ' + t for t in high_titles) if high_titles else '（数据不足）'}

## 用户较少关注的文章（快速跳过、很少互动）
{chr(10).join('- ' + t for t in low_titles) if low_titles else '（数据不足）'}

请分析并输出以下 JSON（不要输出其他内容）：
{{
  "high_interest": [
    {{"topic": "主题名称（简短，4-10字）", "description": "一句话描述用户在这个主题上的关注点", "strength": "high 或 medium"}},
    ...
  ],
  "low_interest": [
    {{"topic": "主题名称", "description": "一句话描述"}},
    ...
  ],
  "attention_guide": "一段自然语言，50-120字，概括用户的整体阅读倾向，供分类器参考。格式示例：'用户高度关注XX and XX方向，尤其是涉及XX的内容应标为read；对XX and XX类内容兴趣较低，可标为glance。'",
  "concentration_note": "请必须严格以【" + current_persona['name'] + "】的专属文风（" + current_persona['style'] + "），撰写一句充满黑色幽默、犀利毒舌且符合其人格特征的调侃格言（30-70字），无情而一针见血地点评用户的整体阅读偏好与信息茧房。句末必须严格附上署名 '" + current_persona['signature'] + "'。"
}}

要求：
- high_interest 提取 3-8 个主题，按关注强度从高到低排列
- low_interest 提取 2-5 个主题
- 主题应跨订阅源归纳，不要按订阅源罗列
- 如果某类文章高参与和低参与中都有，说明用户对该主题的子方向有选择性，请在 description 中体现
- attention_guide 必须具体到可操作，不要说"用户关注科技"这种空话
"""

    logger.info("Calling LLM to extract interest profile...")
    messages = [
        {"role": "system", "content": "You are a helpful reading behavior analyst."},
        {"role": "user", "content": prompt}
    ]
    
    ai_config = settings.get_ai_config("profile")
    ai_config["max_tokens"] = 1500
    
    try:
        response_text = ai.call_chat_completion(ai_config, messages, response_format_json=True)
        cleaned = response_text.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()
        
        start_idx = cleaned.find("{")
        end_idx = cleaned.rfind("}")
        if start_idx != -1 and end_idx != -1:
            cleaned = cleaned[start_idx:end_idx+1]

        parsed = json.loads(cleaned)
    except Exception as e:
        logger.warning(f"LLM call or JSON parsing failed for interest profile ({e}). Using persona fallback snapshot.")
        sample_title = high_titles[0] if high_titles else 'RSS资讯'
        parsed = {
            "high_interest": [{"topic": f"关注 [{sample_title}] 等综合内容", "description": "日常高频阅读与积累", "strength": "high"}],
            "low_interest": [{"topic": "常规新闻", "description": "快速跳过及低互动阅读"}],
            "attention_guide": "用户偏好阅读关注的科技与深度资讯，减少通用新闻展示。",
            "concentration_note": f"{current_persona['style']} {current_persona['signature']}"
        }

    # Post-processing: enforce current_persona signature on concentration_note
    note = parsed.get("concentration_note", "")
    if note:
        import re
        note = re.sub(r'[\s\n]*[—\-]{2,}[^—\-]+$', '', note).strip()
        note = f"{note} {current_persona['signature']}"
        parsed["concentration_note"] = note

    # Post-processing: match entries back to topics
    all_topics = parsed.get('high_interest', []) + parsed.get('low_interest', [])
    for topic_item in all_topics:
        topic_name = topic_item.get('topic', '')
        matched_ids = []
        
        # Split topic name into keywords (chars of length >= 2) for fuzzy lookup
        keywords = [topic_name[i:i+2] for i in range(len(topic_name) - 1)]
        keywords = [kw for kw in keywords if len(kw.strip()) >= 2]
        if not keywords:
            keywords = [topic_name]
            
        for r in rows:
            title = r['title']
            feed = r['feed_name']
            if any(kw in title or kw in feed for kw in keywords):
                matched_ids.append(r['entry_id'])
                
        topic_item['entry_ids'] = matched_ids[:20]  # Limit to top 20 entries

    # Write to database
    with db.get_db() as conn:
        conn.execute("""
            INSERT INTO user_interests (snapshot_date, total_articles, high_engagement,
                low_engagement, topics_json, prompt_text, generated_at)
            VALUES (date('now'), ?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(snapshot_date) DO UPDATE SET
                total_articles = excluded.total_articles,
                high_engagement = excluded.high_engagement,
                low_engagement = excluded.low_engagement,
                topics_json = excluded.topics_json,
                prompt_text = excluded.prompt_text,
                generated_at = excluded.generated_at
        """, (len(rows), len(high), len(low),
              json.dumps(parsed, ensure_ascii=False),
              parsed.get('attention_guide', '')))
        
    logger.info("Successfully updated user interest profile snapshot in database.")

def run_all_feeds_maintenance() -> dict:
    """
    Run daily maintenance for all enabled feeds.
    """
    logger.info("Running daily maintenance job for all feeds")
    report = {}
    
    # 1. Reset classification for all uncategorized entries
    with db.get_db() as conn:
        crud.reset_uncategorized_entries_classification(conn)
        feeds = crud.list_feeds(conn)
        
    # 2. Re-classify those entries first so they map to existing drawers if possible
    from classifier import classify_feed_entries
    for feed in feeds:
        if feed["enabled"]:
            try:
                classify_feed_entries(feed["id"])
            except Exception as e:
                logger.error(f"Pre-maintenance classification failed for feed {feed['id']}: {e}")
                
    # 3. Perform topic promotion, merging and cleaning
    for feed in feeds:
        if not feed["enabled"]:
            continue
        try:
            res = run_maintenance_for_feed(feed["id"])
            if res:
                report[feed["id"]] = res
        except Exception as e:
            logger.error(f"Maintenance job failed for feed {feed['id']}: {e}", exc_info=True)
            
    # 4. Generate user interest profile
    try:
        build_user_interest_profile()
    except Exception as e:
        logger.error(f"Failed to build user interest profile during maintenance: {e}", exc_info=True)
        
    # 5. Clean up old user interests snapshot records (older than 90 days)
    try:
        with db.get_db() as conn:
            conn.execute("DELETE FROM user_interests WHERE snapshot_date < date('now', '-90 days')")
        logger.info("Successfully cleaned up old user interests snapshot records.")
    except Exception as e:
        logger.error(f"Failed to clean up old user interests snapshots: {e}", exc_info=True)
        
    return report
