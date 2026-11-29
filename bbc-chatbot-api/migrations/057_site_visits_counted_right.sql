-- 057 (29 Nov 2026): the visit registry counted right. Migration 056, three days in (5,500 visits): the address was
-- Railway's, the country always empty, nearly one visit in five a crawler's, a chat counted in every later visit
-- of its visitor, and more seconds in sight than on the site in 2,124 visits.
--
-- APPLIED: nu. Run it after the release that fixes bbc-live and the API (the same PR): from then on new rows come in
-- right, and this puts right the rows stored before. What a visitor did stays as it was (page_list: every page's
-- seconds, time in sight and events); only what was worked out from it, wrongly, is worked out again.
--
--   1. The address. bbc-live kept the last X-Forwarded-For entry, which is Railway's own proxy: 56 addresses for the
--      first 5,500 visits, none of them the address any chat came from. A visit whose chat began in it takes the
--      chat's address (the API's, from the visitor's own requests); the others lose the proxy's, never theirs.
--      The release reads X-Real-IP, the visitor's address as Railway's edge saw it.
--   2. The country. The API had it only from Cloudflare, which is not in front of Railway. It is now the country of
--      the browser's time zone (IANA 2026e: zone.tab and the old names browsers still give, America/Indianapolis,
--      Asia/Calcutta): tz_countries, filled into every row that comes without one, and into the rows stored before.
--      A zone of no country (UTC) leaves it empty; a visitor abroad on their home zone counts for home.
--   3. The bots. Crawlers that run the widget (meta-webindexer, meta-externalads, GoogleOther, AdsBot-Google, ...):
--      1,035 of the first 5,500 visits, no chat among them. is_bot says it from the browser line, for every row as
--      it is written; the daily counts leave them out. They stay in the table.
--   4. The chat. A visitor back with an earlier chat counted as a chat in every later visit (41 visits), and a chat
--      begun while the widget still named the earlier one was lost to its visit (3). A visit's chats are the ones begun
--      within it, as the API links one (2 minutes before its first snapshot to 30 minutes after its last, and before
--      the visitor's next visit), whichever the widget named: chat_id is the latest of them, and the contacts, the
--      lead and the CRM count when any of them has them. came_back_to_chat marks a visit back with an earlier chat
--      that began none.
--   5. The time in sight. A tab left open from an earlier visit brought that visit's time along, and a page's first
--      second came before the visit's first snapshot. seconds_seen is counted again from page_list as the API counts
--      it now (visit_registry.seconds_seen): each page from the visit's first snapshot on, all of them at most the
--      visit's time on site.
--
-- RLS on tz_countries, nothing granted to anon or authenticated, as for site_visits. lock_timeout: adding is_bot
-- rewrites site_visits (a few thousand rows) and waits at most 5 s for the job's insert to finish.

BEGIN;
SET LOCAL lock_timeout = '5s';

-- ── 2. The country of a time zone ─────────────────────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.tz_countries (
    tz      text PRIMARY KEY,
    country text NOT NULL CONSTRAINT tz_countries_country CHECK (country ~ '^[A-Z]{2}$')
);
ALTER TABLE public.tz_countries ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.tz_countries FROM anon, authenticated;

-- IANA tzdata 2026e: every zone of zone.tab with its country, and every old name (backward) with its zone's.
INSERT INTO public.tz_countries (tz, country) VALUES
    ('Africa/Abidjan', 'CI'), ('Africa/Accra', 'GH'), ('Africa/Addis_Ababa', 'ET'), ('Africa/Algiers', 'DZ'),
    ('Africa/Asmara', 'ER'), ('Africa/Asmera', 'ER'), ('Africa/Bamako', 'ML'), ('Africa/Bangui', 'CF'),
    ('Africa/Banjul', 'GM'), ('Africa/Bissau', 'GW'), ('Africa/Blantyre', 'MW'), ('Africa/Brazzaville', 'CG'),
    ('Africa/Bujumbura', 'BI'), ('Africa/Cairo', 'EG'), ('Africa/Casablanca', 'MA'), ('Africa/Ceuta', 'ES'),
    ('Africa/Conakry', 'GN'), ('Africa/Dakar', 'SN'), ('Africa/Dar_es_Salaam', 'TZ'), ('Africa/Djibouti', 'DJ'),
    ('Africa/Douala', 'CM'), ('Africa/El_Aaiun', 'EH'), ('Africa/Freetown', 'SL'), ('Africa/Gaborone', 'BW'),
    ('Africa/Harare', 'ZW'), ('Africa/Johannesburg', 'ZA'), ('Africa/Juba', 'SS'), ('Africa/Kampala', 'UG'),
    ('Africa/Khartoum', 'SD'), ('Africa/Kigali', 'RW'), ('Africa/Kinshasa', 'CD'), ('Africa/Lagos', 'NG'),
    ('Africa/Libreville', 'GA'), ('Africa/Lome', 'TG'), ('Africa/Luanda', 'AO'), ('Africa/Lubumbashi', 'CD'),
    ('Africa/Lusaka', 'ZM'), ('Africa/Malabo', 'GQ'), ('Africa/Maputo', 'MZ'), ('Africa/Maseru', 'LS'),
    ('Africa/Mbabane', 'SZ'), ('Africa/Mogadishu', 'SO'), ('Africa/Monrovia', 'LR'), ('Africa/Nairobi', 'KE'),
    ('Africa/Ndjamena', 'TD'), ('Africa/Niamey', 'NE'), ('Africa/Nouakchott', 'MR'), ('Africa/Ouagadougou', 'BF'),
    ('Africa/Porto-Novo', 'BJ'), ('Africa/Sao_Tome', 'ST'), ('Africa/Timbuktu', 'ML'), ('Africa/Tripoli', 'LY'),
    ('Africa/Tunis', 'TN'), ('Africa/Windhoek', 'NA'), ('America/Adak', 'US'), ('America/Anchorage', 'US'),
    ('America/Anguilla', 'AI'), ('America/Antigua', 'AG'), ('America/Araguaina', 'BR'),
    ('America/Argentina/Buenos_Aires', 'AR'), ('America/Argentina/Catamarca', 'AR'),
    ('America/Argentina/ComodRivadavia', 'AR'), ('America/Argentina/Cordoba', 'AR'),
    ('America/Argentina/Jujuy', 'AR'), ('America/Argentina/La_Rioja', 'AR'), ('America/Argentina/Mendoza', 'AR'),
    ('America/Argentina/Rio_Gallegos', 'AR'), ('America/Argentina/Salta', 'AR'),
    ('America/Argentina/San_Juan', 'AR'), ('America/Argentina/San_Luis', 'AR'), ('America/Argentina/Tucuman', 'AR'),
    ('America/Argentina/Ushuaia', 'AR'), ('America/Aruba', 'AW'), ('America/Asuncion', 'PY'),
    ('America/Atikokan', 'CA'), ('America/Atka', 'US'), ('America/Bahia', 'BR'), ('America/Bahia_Banderas', 'MX'),
    ('America/Barbados', 'BB'), ('America/Belem', 'BR'), ('America/Belize', 'BZ'), ('America/Blanc-Sablon', 'CA'),
    ('America/Boa_Vista', 'BR'), ('America/Bogota', 'CO'), ('America/Boise', 'US'), ('America/Buenos_Aires', 'AR'),
    ('America/Cambridge_Bay', 'CA'), ('America/Campo_Grande', 'BR'), ('America/Cancun', 'MX'),
    ('America/Caracas', 'VE'), ('America/Catamarca', 'AR'), ('America/Cayenne', 'GF'), ('America/Cayman', 'KY'),
    ('America/Chicago', 'US'), ('America/Chihuahua', 'MX'), ('America/Ciudad_Juarez', 'MX'),
    ('America/Coral_Harbour', 'CA'), ('America/Cordoba', 'AR'), ('America/Costa_Rica', 'CR'),
    ('America/Coyhaique', 'CL'), ('America/Creston', 'CA'), ('America/Cuiaba', 'BR'), ('America/Curacao', 'CW'),
    ('America/Danmarkshavn', 'GL'), ('America/Dawson', 'CA'), ('America/Dawson_Creek', 'CA'),
    ('America/Denver', 'US'), ('America/Detroit', 'US'), ('America/Dominica', 'DM'), ('America/Edmonton', 'CA'),
    ('America/Eirunepe', 'BR'), ('America/El_Salvador', 'SV'), ('America/Ensenada', 'MX'),
    ('America/Fort_Nelson', 'CA'), ('America/Fort_Wayne', 'US'), ('America/Fortaleza', 'BR'),
    ('America/Glace_Bay', 'CA'), ('America/Godthab', 'GL'), ('America/Goose_Bay', 'CA'),
    ('America/Grand_Turk', 'TC'), ('America/Grenada', 'GD'), ('America/Guadeloupe', 'GP'),
    ('America/Guatemala', 'GT'), ('America/Guayaquil', 'EC'), ('America/Guyana', 'GY'), ('America/Halifax', 'CA'),
    ('America/Havana', 'CU'), ('America/Hermosillo', 'MX'), ('America/Indiana/Indianapolis', 'US'),
    ('America/Indiana/Knox', 'US'), ('America/Indiana/Marengo', 'US'), ('America/Indiana/Petersburg', 'US'),
    ('America/Indiana/Tell_City', 'US'), ('America/Indiana/Vevay', 'US'), ('America/Indiana/Vincennes', 'US'),
    ('America/Indiana/Winamac', 'US'), ('America/Indianapolis', 'US'), ('America/Inuvik', 'CA'),
    ('America/Iqaluit', 'CA'), ('America/Jamaica', 'JM'), ('America/Jujuy', 'AR'), ('America/Juneau', 'US'),
    ('America/Kentucky/Louisville', 'US'), ('America/Kentucky/Monticello', 'US'), ('America/Knox_IN', 'US'),
    ('America/Kralendijk', 'BQ'), ('America/La_Paz', 'BO'), ('America/Lima', 'PE'), ('America/Los_Angeles', 'US'),
    ('America/Louisville', 'US'), ('America/Lower_Princes', 'SX'), ('America/Maceio', 'BR'),
    ('America/Managua', 'NI'), ('America/Manaus', 'BR'), ('America/Marigot', 'MF'), ('America/Martinique', 'MQ'),
    ('America/Matamoros', 'MX'), ('America/Mazatlan', 'MX'), ('America/Mendoza', 'AR'), ('America/Menominee', 'US'),
    ('America/Merida', 'MX'), ('America/Metlakatla', 'US'), ('America/Mexico_City', 'MX'),
    ('America/Miquelon', 'PM'), ('America/Moncton', 'CA'), ('America/Monterrey', 'MX'), ('America/Montevideo', 'UY'),
    ('America/Montreal', 'CA'), ('America/Montserrat', 'MS'), ('America/Nassau', 'BS'), ('America/New_York', 'US'),
    ('America/Nipigon', 'CA'), ('America/Nome', 'US'), ('America/Noronha', 'BR'),
    ('America/North_Dakota/Beulah', 'US'), ('America/North_Dakota/Center', 'US'),
    ('America/North_Dakota/New_Salem', 'US'), ('America/Nuuk', 'GL'), ('America/Ojinaga', 'MX'),
    ('America/Panama', 'PA'), ('America/Pangnirtung', 'CA'), ('America/Paramaribo', 'SR'), ('America/Phoenix', 'US'),
    ('America/Port-au-Prince', 'HT'), ('America/Port_of_Spain', 'TT'), ('America/Porto_Acre', 'BR'),
    ('America/Porto_Velho', 'BR'), ('America/Puerto_Rico', 'PR'), ('America/Punta_Arenas', 'CL'),
    ('America/Rainy_River', 'CA'), ('America/Rankin_Inlet', 'CA'), ('America/Recife', 'BR'),
    ('America/Regina', 'CA'), ('America/Resolute', 'CA'), ('America/Rio_Branco', 'BR'), ('America/Rosario', 'AR'),
    ('America/Santa_Isabel', 'MX'), ('America/Santarem', 'BR'), ('America/Santiago', 'CL'),
    ('America/Santo_Domingo', 'DO'), ('America/Sao_Paulo', 'BR'), ('America/Scoresbysund', 'GL'),
    ('America/Shiprock', 'US'), ('America/Sitka', 'US'), ('America/St_Barthelemy', 'BL'), ('America/St_Johns', 'CA'),
    ('America/St_Kitts', 'KN'), ('America/St_Lucia', 'LC'), ('America/St_Thomas', 'VI'),
    ('America/St_Vincent', 'VC'), ('America/Swift_Current', 'CA'), ('America/Tegucigalpa', 'HN'),
    ('America/Thule', 'GL'), ('America/Thunder_Bay', 'CA'), ('America/Tijuana', 'MX'), ('America/Toronto', 'CA'),
    ('America/Tortola', 'VG'), ('America/Vancouver', 'CA'), ('America/Virgin', 'VI'), ('America/Whitehorse', 'CA'),
    ('America/Winnipeg', 'CA'), ('America/Yakutat', 'US'), ('America/Yellowknife', 'CA'), ('Antarctica/Casey', 'AQ'),
    ('Antarctica/Davis', 'AQ'), ('Antarctica/DumontDUrville', 'AQ'), ('Antarctica/Macquarie', 'AU'),
    ('Antarctica/Mawson', 'AQ'), ('Antarctica/McMurdo', 'AQ'), ('Antarctica/Palmer', 'AQ'),
    ('Antarctica/Rothera', 'AQ'), ('Antarctica/South_Pole', 'AQ'), ('Antarctica/Syowa', 'AQ'),
    ('Antarctica/Troll', 'AQ'), ('Antarctica/Vostok', 'AQ'), ('Arctic/Longyearbyen', 'SJ'), ('Asia/Aden', 'YE'),
    ('Asia/Almaty', 'KZ'), ('Asia/Amman', 'JO'), ('Asia/Anadyr', 'RU'), ('Asia/Aqtau', 'KZ'), ('Asia/Aqtobe', 'KZ'),
    ('Asia/Ashgabat', 'TM'), ('Asia/Ashkhabad', 'TM'), ('Asia/Atyrau', 'KZ'), ('Asia/Baghdad', 'IQ'),
    ('Asia/Bahrain', 'BH'), ('Asia/Baku', 'AZ'), ('Asia/Bangkok', 'TH'), ('Asia/Barnaul', 'RU'),
    ('Asia/Beirut', 'LB'), ('Asia/Bishkek', 'KG'), ('Asia/Brunei', 'BN'), ('Asia/Calcutta', 'IN'),
    ('Asia/Chita', 'RU'), ('Asia/Choibalsan', 'MN'), ('Asia/Chongqing', 'CN'), ('Asia/Chungking', 'CN'),
    ('Asia/Colombo', 'LK'), ('Asia/Dacca', 'BD'), ('Asia/Damascus', 'SY'), ('Asia/Dhaka', 'BD'), ('Asia/Dili', 'TL'),
    ('Asia/Dubai', 'AE'), ('Asia/Dushanbe', 'TJ'), ('Asia/Famagusta', 'CY'), ('Asia/Gaza', 'PS'),
    ('Asia/Harbin', 'CN'), ('Asia/Hebron', 'PS'), ('Asia/Ho_Chi_Minh', 'VN'), ('Asia/Hong_Kong', 'HK'),
    ('Asia/Hovd', 'MN'), ('Asia/Irkutsk', 'RU'), ('Asia/Istanbul', 'TR'), ('Asia/Jakarta', 'ID'),
    ('Asia/Jayapura', 'ID'), ('Asia/Jerusalem', 'IL'), ('Asia/Kabul', 'AF'), ('Asia/Kamchatka', 'RU'),
    ('Asia/Karachi', 'PK'), ('Asia/Kashgar', 'CN'), ('Asia/Kathmandu', 'NP'), ('Asia/Katmandu', 'NP'),
    ('Asia/Khandyga', 'RU'), ('Asia/Kolkata', 'IN'), ('Asia/Krasnoyarsk', 'RU'), ('Asia/Kuala_Lumpur', 'MY'),
    ('Asia/Kuching', 'MY'), ('Asia/Kuwait', 'KW'), ('Asia/Macao', 'MO'), ('Asia/Macau', 'MO'),
    ('Asia/Magadan', 'RU'), ('Asia/Makassar', 'ID'), ('Asia/Manila', 'PH'), ('Asia/Muscat', 'OM'),
    ('Asia/Nicosia', 'CY'), ('Asia/Novokuznetsk', 'RU'), ('Asia/Novosibirsk', 'RU'), ('Asia/Omsk', 'RU'),
    ('Asia/Oral', 'KZ'), ('Asia/Phnom_Penh', 'KH'), ('Asia/Pontianak', 'ID'), ('Asia/Pyongyang', 'KP'),
    ('Asia/Qatar', 'QA'), ('Asia/Qostanay', 'KZ'), ('Asia/Qyzylorda', 'KZ'), ('Asia/Rangoon', 'MM'),
    ('Asia/Riyadh', 'SA'), ('Asia/Saigon', 'VN'), ('Asia/Sakhalin', 'RU'), ('Asia/Samarkand', 'UZ'),
    ('Asia/Seoul', 'KR'), ('Asia/Shanghai', 'CN'), ('Asia/Singapore', 'SG'), ('Asia/Srednekolymsk', 'RU'),
    ('Asia/Taipei', 'TW'), ('Asia/Tashkent', 'UZ'), ('Asia/Tbilisi', 'GE'), ('Asia/Tehran', 'IR'),
    ('Asia/Tel_Aviv', 'IL'), ('Asia/Thimbu', 'BT'), ('Asia/Thimphu', 'BT'), ('Asia/Tokyo', 'JP'),
    ('Asia/Tomsk', 'RU'), ('Asia/Ujung_Pandang', 'ID'), ('Asia/Ulaanbaatar', 'MN'), ('Asia/Ulan_Bator', 'MN'),
    ('Asia/Urumqi', 'CN'), ('Asia/Ust-Nera', 'RU'), ('Asia/Vientiane', 'LA'), ('Asia/Vladivostok', 'RU'),
    ('Asia/Yakutsk', 'RU'), ('Asia/Yangon', 'MM'), ('Asia/Yekaterinburg', 'RU'), ('Asia/Yerevan', 'AM'),
    ('Atlantic/Azores', 'PT'), ('Atlantic/Bermuda', 'BM'), ('Atlantic/Canary', 'ES'), ('Atlantic/Cape_Verde', 'CV'),
    ('Atlantic/Faeroe', 'FO'), ('Atlantic/Faroe', 'FO'), ('Atlantic/Jan_Mayen', 'NO'), ('Atlantic/Madeira', 'PT'),
    ('Atlantic/Reykjavik', 'IS'), ('Atlantic/South_Georgia', 'GS'), ('Atlantic/St_Helena', 'SH'),
    ('Atlantic/Stanley', 'FK'), ('Australia/ACT', 'AU'), ('Australia/Adelaide', 'AU'), ('Australia/Brisbane', 'AU'),
    ('Australia/Broken_Hill', 'AU'), ('Australia/Canberra', 'AU'), ('Australia/Currie', 'AU'),
    ('Australia/Darwin', 'AU'), ('Australia/Eucla', 'AU'), ('Australia/Hobart', 'AU'), ('Australia/LHI', 'AU'),
    ('Australia/Lindeman', 'AU'), ('Australia/Lord_Howe', 'AU'), ('Australia/Melbourne', 'AU'),
    ('Australia/NSW', 'AU'), ('Australia/North', 'AU'), ('Australia/Perth', 'AU'), ('Australia/Queensland', 'AU'),
    ('Australia/South', 'AU'), ('Australia/Sydney', 'AU'), ('Australia/Tasmania', 'AU'),
    ('Australia/Victoria', 'AU'), ('Australia/West', 'AU'), ('Australia/Yancowinna', 'AU'), ('Brazil/Acre', 'BR'),
    ('Brazil/DeNoronha', 'BR'), ('Brazil/East', 'BR'), ('Brazil/West', 'BR'), ('Canada/Atlantic', 'CA'),
    ('Canada/Central', 'CA'), ('Canada/Eastern', 'CA'), ('Canada/Mountain', 'CA'), ('Canada/Newfoundland', 'CA'),
    ('Canada/Pacific', 'CA'), ('Canada/Saskatchewan', 'CA'), ('Canada/Yukon', 'CA'), ('Chile/Continental', 'CL'),
    ('Chile/EasterIsland', 'CL'), ('Cuba', 'CU'), ('Egypt', 'EG'), ('Eire', 'IE'), ('Europe/Amsterdam', 'NL'),
    ('Europe/Andorra', 'AD'), ('Europe/Astrakhan', 'RU'), ('Europe/Athens', 'GR'), ('Europe/Belfast', 'GB'),
    ('Europe/Belgrade', 'RS'), ('Europe/Berlin', 'DE'), ('Europe/Bratislava', 'SK'), ('Europe/Brussels', 'BE'),
    ('Europe/Bucharest', 'RO'), ('Europe/Budapest', 'HU'), ('Europe/Busingen', 'DE'), ('Europe/Chisinau', 'MD'),
    ('Europe/Copenhagen', 'DK'), ('Europe/Dublin', 'IE'), ('Europe/Gibraltar', 'GI'), ('Europe/Guernsey', 'GG'),
    ('Europe/Helsinki', 'FI'), ('Europe/Isle_of_Man', 'IM'), ('Europe/Istanbul', 'TR'), ('Europe/Jersey', 'JE'),
    ('Europe/Kaliningrad', 'RU'), ('Europe/Kiev', 'UA'), ('Europe/Kirov', 'RU'), ('Europe/Kyiv', 'UA'),
    ('Europe/Lisbon', 'PT'), ('Europe/Ljubljana', 'SI'), ('Europe/London', 'GB'), ('Europe/Luxembourg', 'LU'),
    ('Europe/Madrid', 'ES'), ('Europe/Malta', 'MT'), ('Europe/Mariehamn', 'AX'), ('Europe/Minsk', 'BY'),
    ('Europe/Monaco', 'MC'), ('Europe/Moscow', 'RU'), ('Europe/Nicosia', 'CY'), ('Europe/Oslo', 'NO'),
    ('Europe/Paris', 'FR'), ('Europe/Podgorica', 'ME'), ('Europe/Prague', 'CZ'), ('Europe/Riga', 'LV'),
    ('Europe/Rome', 'IT'), ('Europe/Samara', 'RU'), ('Europe/San_Marino', 'SM'), ('Europe/Sarajevo', 'BA'),
    ('Europe/Saratov', 'RU'), ('Europe/Simferopol', 'UA'), ('Europe/Skopje', 'MK'), ('Europe/Sofia', 'BG'),
    ('Europe/Stockholm', 'SE'), ('Europe/Tallinn', 'EE'), ('Europe/Tirane', 'AL'), ('Europe/Tiraspol', 'MD'),
    ('Europe/Ulyanovsk', 'RU'), ('Europe/Uzhgorod', 'UA'), ('Europe/Vaduz', 'LI'), ('Europe/Vatican', 'VA'),
    ('Europe/Vienna', 'AT'), ('Europe/Vilnius', 'LT'), ('Europe/Volgograd', 'RU'), ('Europe/Warsaw', 'PL'),
    ('Europe/Zagreb', 'HR'), ('Europe/Zaporozhye', 'UA'), ('Europe/Zurich', 'CH'), ('GB', 'GB'), ('GB-Eire', 'GB'),
    ('Hongkong', 'HK'), ('Iceland', 'IS'), ('Indian/Antananarivo', 'MG'), ('Indian/Chagos', 'IO'),
    ('Indian/Christmas', 'CX'), ('Indian/Cocos', 'CC'), ('Indian/Comoro', 'KM'), ('Indian/Kerguelen', 'TF'),
    ('Indian/Mahe', 'SC'), ('Indian/Maldives', 'MV'), ('Indian/Mauritius', 'MU'), ('Indian/Mayotte', 'YT'),
    ('Indian/Reunion', 'RE'), ('Iran', 'IR'), ('Israel', 'IL'), ('Jamaica', 'JM'), ('Japan', 'JP'),
    ('Kwajalein', 'MH'), ('Libya', 'LY'), ('Mexico/BajaNorte', 'MX'), ('Mexico/BajaSur', 'MX'),
    ('Mexico/General', 'MX'), ('NZ', 'NZ'), ('NZ-CHAT', 'NZ'), ('Navajo', 'US'), ('PRC', 'CN'),
    ('Pacific/Apia', 'WS'), ('Pacific/Auckland', 'NZ'), ('Pacific/Bougainville', 'PG'), ('Pacific/Chatham', 'NZ'),
    ('Pacific/Chuuk', 'FM'), ('Pacific/Easter', 'CL'), ('Pacific/Efate', 'VU'), ('Pacific/Enderbury', 'KI'),
    ('Pacific/Fakaofo', 'TK'), ('Pacific/Fiji', 'FJ'), ('Pacific/Funafuti', 'TV'), ('Pacific/Galapagos', 'EC'),
    ('Pacific/Gambier', 'PF'), ('Pacific/Guadalcanal', 'SB'), ('Pacific/Guam', 'GU'), ('Pacific/Honolulu', 'US'),
    ('Pacific/Johnston', 'US'), ('Pacific/Kanton', 'KI'), ('Pacific/Kiritimati', 'KI'), ('Pacific/Kosrae', 'FM'),
    ('Pacific/Kwajalein', 'MH'), ('Pacific/Majuro', 'MH'), ('Pacific/Marquesas', 'PF'), ('Pacific/Midway', 'UM'),
    ('Pacific/Nauru', 'NR'), ('Pacific/Niue', 'NU'), ('Pacific/Norfolk', 'NF'), ('Pacific/Noumea', 'NC'),
    ('Pacific/Pago_Pago', 'AS'), ('Pacific/Palau', 'PW'), ('Pacific/Pitcairn', 'PN'), ('Pacific/Pohnpei', 'FM'),
    ('Pacific/Ponape', 'FM'), ('Pacific/Port_Moresby', 'PG'), ('Pacific/Rarotonga', 'CK'), ('Pacific/Saipan', 'MP'),
    ('Pacific/Samoa', 'AS'), ('Pacific/Tahiti', 'PF'), ('Pacific/Tarawa', 'KI'), ('Pacific/Tongatapu', 'TO'),
    ('Pacific/Truk', 'FM'), ('Pacific/Wake', 'UM'), ('Pacific/Wallis', 'WF'), ('Pacific/Yap', 'FM'),
    ('Poland', 'PL'), ('Portugal', 'PT'), ('ROC', 'TW'), ('ROK', 'KR'), ('Singapore', 'SG'), ('Turkey', 'TR'),
    ('US/Alaska', 'US'), ('US/Aleutian', 'US'), ('US/Arizona', 'US'), ('US/Central', 'US'),
    ('US/East-Indiana', 'US'), ('US/Eastern', 'US'), ('US/Hawaii', 'US'), ('US/Indiana-Starke', 'US'),
    ('US/Michigan', 'US'), ('US/Mountain', 'US'), ('US/Pacific', 'US'), ('US/Samoa', 'AS'), ('W-SU', 'RU')
ON CONFLICT (tz) DO UPDATE SET country = EXCLUDED.country;

-- A row that comes without a country takes its time zone's (the widget's own, from the API, wins when there is one).
CREATE OR REPLACE FUNCTION public.site_visits_country()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
    IF NEW.country IS NULL AND NEW.tz IS NOT NULL THEN
        NEW.country := (SELECT t.country FROM public.tz_countries t WHERE t.tz = NEW.tz);
    END IF;
    RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS site_visits_country ON public.site_visits;
CREATE TRIGGER site_visits_country
    BEFORE INSERT OR UPDATE OF country, tz ON public.site_visits
    FOR EACH ROW EXECUTE FUNCTION public.site_visits_country();

-- ── 3. The bots ───────────────────────────────────────────────────────────────────────────────────────────────

-- A crawler's own words in its browser line. "bot" as a word's end (Googlebot, AdsBot-Google, bingbot), never a
-- phone called Cubot.
ALTER TABLE public.site_visits ADD COLUMN IF NOT EXISTS is_bot boolean NOT NULL GENERATED ALWAYS AS (
    COALESCE(user_agent ~* '(bot\M|crawl|spider|slurp|webindexer|externalagent|externalads|externalhit|googleother|google-|mediapartners|headless|lighthouse|ptst/|phantomjs|bingpreview)'
             AND user_agent !~* 'cubot', false)
) STORED;

-- ── 4. The views: a visit's chat is the one begun within it ───────────────────────────────────────────────────

DROP VIEW IF EXISTS public.site_visits_daily;
DROP VIEW IF EXISTS public.site_visits_full;

-- conversation_id is the chat the widget named. The visit's own are the chats begun within it, named or not: chat_id
-- is the latest of them (the contacts, the chat's and the lead's columns are its), chats_begun how many, and
-- any_contact, any_lead and any_in_crm say whether any of them has one, which the daily counts go by.
CREATE VIEW public.site_visits_full WITH (security_invoker = true) AS
SELECT v.*,
       EXISTS (SELECT 1 FROM public.site_visits p
               WHERE p.visitor_id = v.visitor_id AND p.started_at < v.started_at) AS returning,
       c.visitor_name,
       c.visitor_email,
       c.visitor_phone,
       c.status            AS chat_status,
       c.mode              AS chat_mode,
       c.assigned_agent_id,
       l.id                AS lead_id,
       l.tier              AS lead_tier,
       l.score             AS lead_score,
       COALESCE(l.created_in_crm, false) AS in_crm,
       l.crm_lead_id,
       w.chat_id,
       COALESCE(w.chats_begun, 0)         AS chats_begun,
       COALESCE(w.any_contact, false)     AS any_contact,
       COALESCE(w.any_lead, false)        AS any_lead,
       COALESCE(w.any_in_crm, false)      AS any_in_crm,
       COALESCE(w.chat_id IS NULL AND named.created_at < v.started_at - interval '120 seconds', false) AS came_back_to_chat
FROM public.site_visits v
LEFT JOIN LATERAL (
    SELECT (array_agg(cv.id ORDER BY cv.created_at DESC, cv.id DESC))[1] AS chat_id,
           count(*)                                                   AS chats_begun,
           bool_or(COALESCE(cv.visitor_email, '') <> '' OR COALESCE(cv.visitor_phone, '') <> '') AS any_contact,
           bool_or(lv.id IS NOT NULL)                                 AS any_lead,
           bool_or(COALESCE(lv.created_in_crm, false))                AS any_in_crm
    FROM public.conversations cv
    LEFT JOIN public.leads lv ON lv.conversation_id = cv.id
    WHERE (cv.id = v.conversation_id OR cv.visitor_id = v.visitor_id)
      AND cv.created_at >= v.started_at - interval '120 seconds'
      AND cv.created_at <= v.ended_at + interval '1800 seconds'
      AND cv.created_at < COALESCE((SELECT min(n.started_at) FROM public.site_visits n
                                    WHERE n.visitor_id = v.visitor_id AND n.started_at > v.started_at),
                                   'infinity'::timestamptz) - interval '120 seconds'
) w ON true
LEFT JOIN public.conversations c ON c.id = w.chat_id
LEFT JOIN public.conversations named ON named.id = v.conversation_id
LEFT JOIN public.leads l ON l.conversation_id = c.id;

REVOKE ALL ON public.site_visits_full FROM anon, authenticated;

-- People only (no bots); a chat, its contacts, its lead and the CRM counted in the visit they began in, once a visit.
CREATE VIEW public.site_visits_daily WITH (security_invoker = true) AS
SELECT (f.started_at AT TIME ZONE 'America/New_York')::date                AS day,
       COALESCE(NULLIF(f.source, ''), 'site')                              AS source,
       COALESCE(NULLIF(f.channel, ''), '')                                 AS channel,
       COALESCE(NULLIF(f.device, ''), '')                                  AS device,
       f.returning,
       COALESCE(NULLIF(f.card_trigger, ''), '')                            AS card_trigger,
       COALESCE(NULLIF(f.card_variant, ''), '')                            AS card_variant,
       count(*)                                                            AS visits,
       count(*) FILTER (WHERE f.card_state IS NOT NULL)                    AS cards,
       count(*) FILTER (WHERE f.card_state = 'engaged')                    AS engaged,
       count(*) FILTER (WHERE f.card_state = 'dismissed')                  AS dismissed,
       count(*) FILTER (WHERE f.chat_id IS NOT NULL)                       AS chats,
       count(*) FILTER (WHERE f.any_contact)                               AS contacts,
       count(*) FILTER (WHERE f.any_lead)                                  AS leads,
       count(*) FILTER (WHERE f.any_in_crm)                                AS in_crm,
       sum(f.seconds_on_site)                                              AS seconds_on_site,
       count(*) FILTER (WHERE f.came_back_to_chat)                         AS came_back_to_chat,
       sum(f.seconds_seen)                                                 AS seconds_seen
FROM public.site_visits_full f
WHERE NOT f.is_bot
GROUP BY 1, 2, 3, 4, 5, 6, 7;

REVOKE ALL ON public.site_visits_daily FROM anon, authenticated;

-- ── The rows stored before ────────────────────────────────────────────────────────────────────────────────────

-- 2. Their country, from their time zone.
UPDATE public.site_visits v
   SET country = t.country
  FROM public.tz_countries t
 WHERE t.tz = v.tz AND v.country IS NULL;

-- 1. Their address. Every one stored before 29 Nov 2026 07:00 UTC is a proxy's (checked: none is the address of any
-- chat); a row stored later with one of them is too. The chat begun in the visit gives the visitor's own. An address
-- some chat came from is never taken for a proxy's, so a second run leaves the addresses the first one put back.
CREATE TEMP TABLE site_visits_proxy_ips ON COMMIT DROP AS
SELECT v.ip FROM public.site_visits v WHERE v.ip IS NOT NULL AND v.created_at < '2026-11-29 07:00:00+00'
EXCEPT
SELECT (c.metadata->>'client_ip')::inet FROM public.conversations c
WHERE pg_input_is_valid(c.metadata->>'client_ip', 'inet');

UPDATE public.site_visits v
   SET ip = (c.metadata->>'client_ip')::inet
  FROM public.site_visits_full f
  JOIN public.conversations c ON c.id = f.chat_id
 WHERE f.id = v.id
   AND v.ip IN (SELECT ip FROM site_visits_proxy_ips)
   AND CASE WHEN pg_input_is_valid(c.metadata->>'client_ip', 'inet')
            THEN (c.metadata->>'client_ip')::inet NOT IN (SELECT ip FROM site_visits_proxy_ips)
            ELSE false END;

UPDATE public.site_visits
   SET ip = NULL
 WHERE ip IN (SELECT ip FROM site_visits_proxy_ips);

-- 5. Their time in sight, counted again from their pages as visit_registry.seconds_seen counts it: a page's time in
-- sight (a whole number), at most from the visit's first snapshot to the page's last (all of the visit when the page
-- has no time heard), all of them at most the time on site.
UPDATE public.site_visits v
   SET seconds_seen = s.seen
  FROM (
    SELECT x.id,
           LEAST(x.seconds_on_site, COALESCE(sum(
               CASE WHEN jsonb_typeof(p->'seen') = 'number' AND (p->>'seen') ~ '^[0-9]{1,9}$'
                    THEN LEAST((p->>'seen')::bigint, 86400,
                               GREATEST(CASE WHEN jsonb_typeof(p->'at') = 'number' AND (p->>'at') ~ '^[0-9]{1,12}$'
                                             THEN (p->>'at')::bigint - extract(epoch FROM x.started_at)::bigint
                                             ELSE x.seconds_on_site END, 0))
                    ELSE 0 END), 0))::integer AS seen
    FROM public.site_visits x
    LEFT JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(x.page_list) = 'array' THEN x.page_list
                                                ELSE '[]'::jsonb END) p ON true
    GROUP BY x.id, x.seconds_on_site, x.started_at
  ) s
 WHERE s.id = v.id AND v.seconds_seen IS DISTINCT FROM s.seen;

COMMIT;
