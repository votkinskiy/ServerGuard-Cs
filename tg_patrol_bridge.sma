#include <amxmodx>
#include <grip>

#define PLUGIN  "TG Patrol Bridge"
#define VERSION "1.0.0"
#define AUTHOR  "CS Pilot"

#define MAX_PLAYERS_SLOTS 33
#define ABUSE_WINDOW_SEC  600.0   // Окно отслеживания массовых банов (10 минут)

// Конфигурационные квары
new g_szApiUrl[192];
new g_szBridgeToken[64];
new g_szChatId[32];
new g_iServerId;
new g_iReportCooldown;
new g_iAbuseLimit;
new g_iNotifyAdminConnect;

// Состояние игроков
new Float:g_flLastReport[MAX_PLAYERS_SLOTS];
new g_iSelectedTarget[MAX_PLAYERS_SLOTS];

// Счётчик наказаний для анти-беспредела админов
new g_iAdminActionCount[MAX_PLAYERS_SLOTS];
new Float:g_flAdminWindowStart[MAX_PLAYERS_SLOTS];

new const g_szReasons[][] = {
    "WH / Aim (Читы)",
    "Оскорбления / Неадекват",
    "Флуд в микрофон / Чат",
    "Багоюз / Помеха игре"
};

public plugin_init()
{
    register_plugin(PLUGIN, VERSION, AUTHOR);

    // Квары (прописываются в amxx.cfg)
    // Для своих серверов: https://api.telegram.org/botТОКЕН_БОТА/sendMessage
    // Для публичного бота (через прокси): https://your-worker.workers.dev/send
    bind_pcvar_string(
        create_cvar("tg_api_url", "https://api.telegram.org/botYOUR_TOKEN/sendMessage"),
        g_szApiUrl, charsmax(g_szApiUrl)
    );
    bind_pcvar_string(
        create_cvar("tg_bridge_token", ""),
        g_szBridgeToken, charsmax(g_szBridgeToken)
    );
    bind_pcvar_string(
        create_cvar("tg_admin_chat_id", ""),
        g_szChatId, charsmax(g_szChatId)
    );
    bind_pcvar_num(create_cvar("tg_server_id", "1"), g_iServerId);
    bind_pcvar_num(create_cvar("tg_report_cooldown", "60"), g_iReportCooldown);
    bind_pcvar_num(create_cvar("tg_abuse_limit", "3"), g_iAbuseLimit);
    bind_pcvar_num(create_cvar("tg_notify_admin_connect", "1"), g_iNotifyAdminConnect);

    register_clcmd("say /report", "Cmd_Report");
    register_clcmd("say_team /report", "Cmd_Report");
    register_clcmd("say /rep", "Cmd_Report");
}

public client_disconnected(id)
{
    g_flLastReport[id] = 0.0;
    g_iSelectedTarget[id] = 0;
    g_iAdminActionCount[id] = 0;
    g_flAdminWindowStart[id] = 0.0;
}

public client_putinserver(id)
{
    if (!g_iNotifyAdminConnect || is_user_bot(id) || is_user_hltv(id))
        return;

    if (get_user_flags(id) & ADMIN_BAN)
    {
        set_task(3.0, "Task_NotifyAdminConnect", id);
    }
}

public Task_NotifyAdminConnect(id)
{
    if (!is_user_connected(id))
        return;

    new szName[32], szAuth[35], szIp[24];
    get_user_name(id, szName, charsmax(szName));
    get_user_authid(id, szAuth, charsmax(szAuth));
    get_user_ip(id, szIp, charsmax(szIp), 1);

    new szSafeName[64];
    JsonEscape(szName, szSafeName, charsmax(szSafeName));

    new szMsg[512];
    formatex(szMsg, charsmax(szMsg),
        "🔑 <b>Вход админа на сервер</b>\n👤 Ник: <code>%s</code>\n🆔 SteamID: <code>%s</code>\n🌐 IP: <code>%s</code>",
        szSafeName, szAuth, szIp
    );
    SendTelegramMessage(szMsg, "");
}

// ============================================================================
// АНТИ-БЕСПРЕДЕЛ АДМИНОВ (ОТСЛЕЖИВАНИЕ МАССОВЫХ БАНОВ И КИКОВ)
// ============================================================================

public client_command(id)
{
    if (!is_user_connected(id) || !(get_user_flags(id) & ADMIN_BAN))
        return PLUGIN_CONTINUE;

    new szCmd[32];
    read_argv(0, szCmd, charsmax(szCmd));

    if (equali(szCmd, "amx_ban") || equali(szCmd, "amx_banip")
        || equali(szCmd, "fb_ban") || equali(szCmd, "amx_kick"))
    {
        new Float:flNow = get_gametime();
        if (flNow - g_flAdminWindowStart[id] > ABUSE_WINDOW_SEC)
        {
            g_flAdminWindowStart[id] = flNow;
            g_iAdminActionCount[id] = 0;
        }

        g_iAdminActionCount[id]++;

        if (g_iAdminActionCount[id] >= g_iAbuseLimit)
        {
            new szName[32], szAuth[35], szIp[24], szSafeName[64];
            get_user_name(id, szName, charsmax(szName));
            get_user_authid(id, szAuth, charsmax(szAuth));
            get_user_ip(id, szIp, charsmax(szIp), 1);
            JsonEscape(szName, szSafeName, charsmax(szSafeName));

            new szAlert[640];
            formatex(szAlert, charsmax(szAlert),
                "🚨 <b>Анти-беспредел админов!</b>\n👤 Админ: <code>%s</code>\n🆔 SteamID: <code>%s</code>\n🌐 IP: <code>%s</code>\n⚡ Команда: <code>%s</code>\n📊 Действий за 10 мин: <b>%d</b>",
                szSafeName, szAuth, szIp, szCmd, g_iAdminActionCount[id]
            );
            SendTelegramMessage(szAlert, "");
        }
    }
    return PLUGIN_CONTINUE;
}

// ============================================================================
// КОМАНДА /report (МЕНЮ ВЫБОРА ИГРОКА И ПРИЧИНЫ)
// ============================================================================

public Cmd_Report(id)
{
    if (!is_user_connected(id))
        return PLUGIN_HANDLED;

    new Float:flNow = get_gametime();
    if (flNow - g_flLastReport[id] < float(g_iReportCooldown))
    {
        new iLeft = floatround(float(g_iReportCooldown) - (flNow - g_flLastReport[id]));
        client_print_color(id, print_team_default, "^4[Патруль]^1 Повторную жалобу можно отправить через ^3%d сек.^1", iLeft);
        return PLUGIN_HANDLED;
    }

    new iMenu = menu_create("\y[Патруль] \wВыберите нарушителя:", "Handler_TargetMenu");
    new szPlayers[32], iNum, szName[32], szUserId[12];
    get_players(szPlayers, iNum, "ch"); // без ботов и HLTV

    new iAdded = 0;
    for (new i = 0; i < iNum; i++)
    {
        new target = szPlayers[i];
        if (target == id)
            continue;

        get_user_name(target, szName, charsmax(szName));
        num_to_str(get_user_userid(target), szUserId, charsmax(szUserId));
        menu_additem(iMenu, szName, szUserId);
        iAdded++;
    }

    if (iAdded == 0)
    {
        menu_destroy(iMenu);
        client_print_color(id, print_team_default, "^4[Патруль]^1 На сервере нет других игроков для жалобы.");
        return PLUGIN_HANDLED;
    }

    menu_setprop(iMenu, MPROP_EXITNAME, "Отмена");
    menu_display(id, iMenu, 0);
    return PLUGIN_HANDLED;
}

public Handler_TargetMenu(id, iMenu, iItem)
{
    if (iItem == MENU_EXIT)
    {
        menu_destroy(iMenu);
        return PLUGIN_HANDLED;
    }

    new szData[12], szName[32], iAccess, iCallback;
    menu_item_getinfo(iMenu, iItem, iAccess, szData, charsmax(szData), szName, charsmax(szName), iCallback);
    menu_destroy(iMenu);

    new iTargetUserId = str_to_num(szData);
    new iTarget = find_player("k", iTargetUserId);
    if (!iTarget || !is_user_connected(iTarget))
    {
        client_print_color(id, print_team_default, "^4[Патруль]^1 Игрок уже вышел с сервера.");
        return PLUGIN_HANDLED;
    }

    g_iSelectedTarget[id] = iTargetUserId;

    new iReasonMenu = menu_create("\y[Патруль] \wВыберите причину жалобы:", "Handler_ReasonMenu");
    for (new i = 0; i < sizeof(g_szReasons); i++)
    {
        menu_additem(iReasonMenu, g_szReasons[i]);
    }
    menu_setprop(iReasonMenu, MPROP_EXITNAME, "Отмена");
    menu_display(id, iReasonMenu, 0);
    return PLUGIN_HANDLED;
}

public Handler_ReasonMenu(id, iMenu, iItem)
{
    if (iItem == MENU_EXIT)
    {
        menu_destroy(iMenu);
        return PLUGIN_HANDLED;
    }
    menu_destroy(iMenu);

    if (iItem < 0 || iItem >= sizeof(g_szReasons))
        return PLUGIN_HANDLED;

    new iTarget = find_player("k", g_iSelectedTarget[id]);
    if (!iTarget || !is_user_connected(iTarget))
    {
        client_print_color(id, print_team_default, "^4[Патруль]^1 Игрок уже вышел с сервера.");
        return PLUGIN_HANDLED;
    }

    g_flLastReport[id] = get_gametime();

    new szReporter[32], szTargetName[32], szTargetAuth[35], szMap[32];
    new szSafeReporter[64], szSafeTarget[64];

    get_user_name(id, szReporter, charsmax(szReporter));
    get_user_name(iTarget, szTargetName, charsmax(szTargetName));
    get_user_authid(iTarget, szTargetAuth, charsmax(szTargetAuth));
    get_mapname(szMap, charsmax(szMap));

    JsonEscape(szReporter, szSafeReporter, charsmax(szSafeReporter));
    JsonEscape(szTargetName, szSafeTarget, charsmax(szSafeTarget));

    new iFrags = get_user_frags(iTarget);
    new iDeaths = get_user_deaths(iTarget);

    new szText[768];
    formatex(szText, charsmax(szText),
        "🚨 <b>Новая жалоба /report</b>\n🗺 Карта: <code>%s</code>\n\n🎯 <b>Нарушитель:</b> <code>%s</code>\n🆔 SteamID: <code>%s</code>\n📊 Счёт: <b>%d / %d</b>\n⚠️ Причина: <b>%s</b>\n\n👤 Пожаловался: <code>%s</code>",
        szMap, szSafeTarget, szTargetAuth, iFrags, iDeaths, g_szReasons[iItem], szSafeReporter
    );

    // Inline-кнопки в точном формате обработчика cb_patrol_action в main.py
    new szReplyMarkup[512];
    formatex(szReplyMarkup, charsmax(szReplyMarkup),
        "{\x22inline_keyboard\x22:[[{\x22text\x22:\x22👢 Кикнуть\x22,\x22callback_data\x22:\x22patrol:kick:%d:%s\x22},{\x22text\x22:\x22🔨 Бан 1 дн.\x22,\x22callback_data\x22:\x22patrol:ban1d:%d:%s\x22}],[{\x22text\x22:\x22⛔ Бан навсегда\x22,\x22callback_data\x22:\x22patrol:banperm:%d:%s\x22}]]}",
        g_iServerId, szTargetAuth,
        g_iServerId, szTargetAuth,
        g_iServerId, szTargetAuth
    );

    SendTelegramMessage(szText, szReplyMarkup);
    client_print_color(id, print_team_default, "^4[Патруль]^1 Жалоба на ^3%s^1 отправлена администраторам в Telegram!", szTargetName);
    return PLUGIN_HANDLED;
}

// ============================================================================
// ОТПРАВКА HTTPS-ЗАПРОСА ЧЕРЕЗ МОДУЛЬ gRIP
// ============================================================================

stock SendTelegramMessage(const szHtmlText[], const szReplyMarkupJson[])
{
    if (!g_szApiUrl[0] || !g_szChatId[0])
        return;

    new szPayload[1536];
    if (szReplyMarkupJson[0])
    {
        formatex(szPayload, charsmax(szPayload),
            "{\x22chat_id\x22:\x22%s\x22,\x22text\x22:\x22%s\x22,\x22parse_mode\x22:\x22HTML\x22,\x22reply_markup\x22:%s}",
            g_szChatId, szHtmlText, szReplyMarkupJson
        );
    }
    else
    {
        formatex(szPayload, charsmax(szPayload),
            "{\x22chat_id\x22:\x22%s\x22,\x22text\x22:\x22%s\x22,\x22parse_mode\x22:\x22HTML\x22}",
            g_szChatId, szHtmlText
        );
    }

    new GripBody:body = grip_create_body_from_string(szPayload);
    new GripRequestOptions:opts = grip_create_default_options(5.0);
    grip_options_add_header(opts, "Content-Type", "application/json");
    if (g_szBridgeToken[0])
    {
        grip_options_add_header(opts, "X-Bridge-Token", g_szBridgeToken);
    }

    grip_request(g_szApiUrl, body, GripRequestTypePost, "OnTelegramResponse", opts);

    grip_destroy_body(body);
    grip_destroy_options(opts);
}

public OnTelegramResponse()
{
    if (grip_get_response_state() != GripResponseStateSuccessful)
    {
        log_amx("[TG Patrol] Ошибка отправки сообщения в Telegram API.");
    }
}

stock JsonEscape(const szInput[], szOutput[], iMaxLen)
{
    new j = 0;
    for (new i = 0; szInput[i] != EOS && j < iMaxLen - 2; i++)
    {
        new c = szInput[i];
        if (c == '"' || c == '\')
        {
            szOutput[j++] = '\';
            szOutput[j++] = c;
        }
        else if (c == '^n' || c == '^r')
        {
            szOutput[j++] = ' ';
        }
        else
        {
            szOutput[j++] = c;
        }
    }
    szOutput[j] = EOS;
}