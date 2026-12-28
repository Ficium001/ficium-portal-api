-- 147 — Every country, ready to be set up in the portal admin.
--
-- Six countries were listed, and the rest of the bank side assumed Mauritius in places nobody could change:
--
--  * catalog.country and catalog.currency hold every country and its currency (ISO 3166 and 4217, time zones from IANA).
--    A new one is a draft: nothing opens by itself. Its rules are set in Admin › Countries (market.set).
--  * catalog.country.timezone. A new bank starts with its country's; until now every bank was given Mauritius time.
--  * The dates of a booking and the day a bank must answer by are the bank's own, no longer Mauritius's.
--  * A required document can be for some countries only: a bank in Kenya was asked for the Bank of Mauritius approval.
--  * Ficium's fee for one bank is in that bank's currency. Every fee was filed in rupees, and a deal in another
--    currency with a fixed, minimum or maximum fee could not be booked at all.
--  * Instalments, fees and totals are rounded to what the currency has: none for the CFA franc, 3 for the Kuwaiti dinar.
--
-- The old API works with this database.

CREATE FUNCTION pg_temp.patch_147(p_fn regprocedure, p_from text, p_to text, p_times int DEFAULT 1) RETURNS void LANGUAGE plpgsql AS $$
declare d text := pg_get_functiondef(p_fn);
begin
  if (length(d) - length(replace(d, p_from, ''))) / length(p_from) <> p_times then
    raise exception '147: anchor not found % time(s) in %: %', p_times, p_fn, left(p_from, 80);
  end if;
  execute replace(d, p_from, p_to);
end $$;

-- ---------------------------------------------------------------- 1. countries and currencies
INSERT INTO catalog.currency (code, name, symbol, decimal_places) VALUES
  ('AED', 'United Arab Emirates Dirham', 'AED', 2),
  ('AFN', 'Afghan Afghani', '؋', 2),
  ('ALL', 'Albanian Lek', 'ALL', 2),
  ('AMD', 'Armenian Dram', '֏', 2),
  ('AOA', 'Angolan Kwanza', 'Kz', 2),
  ('ARS', 'Argentine Peso', '$', 2),
  ('AUD', 'Australian Dollar', '$', 2),
  ('AWG', 'Aruban Florin', 'AWG', 2),
  ('AZN', 'Azerbaijani Manat', '₼', 2),
  ('BAM', 'Bosnia-Herzegovina Convertible Mark', 'KM', 2),
  ('BBD', 'Barbadian Dollar', '$', 2),
  ('BDT', 'Bangladeshi Taka', '৳', 2),
  ('BHD', 'Bahraini Dinar', 'BHD', 3),
  ('BIF', 'Burundian Franc', 'BIF', 0),
  ('BMD', 'Bermudan Dollar', '$', 2),
  ('BND', 'Brunei Dollar', '$', 2),
  ('BOB', 'Bolivian Boliviano', 'Bs', 2),
  ('BRL', 'Brazilian Real', 'R$', 2),
  ('BSD', 'Bahamian Dollar', '$', 2),
  ('BTN', 'Bhutanese Ngultrum', 'BTN', 2),
  ('BWP', 'Botswanan Pula', 'P', 2),
  ('BYN', 'Belarusian Ruble', 'BYN', 2),
  ('BZD', 'Belize Dollar', '$', 2),
  ('CAD', 'Canadian Dollar', '$', 2),
  ('CDF', 'Congolese Franc', 'CDF', 2),
  ('CHF', 'Swiss Franc', 'CHF', 2),
  ('CLP', 'Chilean Peso', '$', 0),
  ('CNY', 'Chinese Yuan', '¥', 2),
  ('COP', 'Colombian Peso', '$', 2),
  ('CRC', 'Costa Rican Colón', '₡', 2),
  ('CUP', 'Cuban Peso', '$', 2),
  ('CVE', 'Cape Verdean Escudo', 'CVE', 2),
  ('CZK', 'Czech Koruna', 'Kč', 2),
  ('DJF', 'Djiboutian Franc', 'DJF', 0),
  ('DKK', 'Danish Krone', 'kr', 2),
  ('DOP', 'Dominican Peso', '$', 2),
  ('DZD', 'Algerian Dinar', 'DZD', 2),
  ('EGP', 'Egyptian Pound', 'E£', 2),
  ('ERN', 'Eritrean Nakfa', 'ERN', 2),
  ('ETB', 'Ethiopian Birr', 'ETB', 2),
  ('EUR', 'Euro', '€', 2),
  ('FJD', 'Fijian Dollar', '$', 2),
  ('FKP', 'Falkland Islands Pound', '£', 2),
  ('GBP', 'British Pound', '£', 2),
  ('GEL', 'Georgian Lari', '₾', 2),
  ('GHS', 'Ghanaian Cedi', 'GH₵', 2),
  ('GIP', 'Gibraltar Pound', '£', 2),
  ('GMD', 'Gambian Dalasi', 'GMD', 2),
  ('GNF', 'Guinean Franc', 'FG', 0),
  ('GTQ', 'Guatemalan Quetzal', 'Q', 2),
  ('GYD', 'Guyanaese Dollar', '$', 2),
  ('HKD', 'Hong Kong Dollar', '$', 2),
  ('HNL', 'Honduran Lempira', 'L', 2),
  ('HTG', 'Haitian Gourde', 'HTG', 2),
  ('HUF', 'Hungarian Forint', 'Ft', 2),
  ('IDR', 'Indonesian Rupiah', 'Rp', 2),
  ('ILS', 'Israeli New Shekel', '₪', 2),
  ('INR', 'Indian Rupee', '₹', 2),
  ('IQD', 'Iraqi Dinar', 'IQD', 3),
  ('IRR', 'Iranian Rial', 'IRR', 2),
  ('ISK', 'Icelandic Króna', 'kr', 0),
  ('JMD', 'Jamaican Dollar', '$', 2),
  ('JOD', 'Jordanian Dinar', 'JOD', 3),
  ('JPY', 'Japanese Yen', '¥', 0),
  ('KES', 'Kenyan Shilling', 'KES', 2),
  ('KGS', 'Kyrgyz Som', '⃀', 2),
  ('KHR', 'Cambodian Riel', '៛', 2),
  ('KMF', 'Comorian Franc', 'CF', 0),
  ('KPW', 'North Korean Won', '₩', 2),
  ('KRW', 'South Korean Won', '₩', 0),
  ('KWD', 'Kuwaiti Dinar', 'KWD', 3),
  ('KYD', 'Cayman Islands Dollar', '$', 2),
  ('KZT', 'Kazakhstani Tenge', '₸', 2),
  ('LAK', 'Laotian Kip', '₭', 2),
  ('LBP', 'Lebanese Pound', 'L£', 2),
  ('LKR', 'Sri Lankan Rupee', 'Rs', 2),
  ('LRD', 'Liberian Dollar', '$', 2),
  ('LSL', 'Lesotho Loti', 'LSL', 2),
  ('LYD', 'Libyan Dinar', 'LYD', 3),
  ('MAD', 'Moroccan Dirham', 'MAD', 2),
  ('MDL', 'Moldovan Leu', 'MDL', 2),
  ('MGA', 'Malagasy Ariary', 'Ar', 2),
  ('MKD', 'Macedonian Denar', 'MKD', 2),
  ('MMK', 'Myanmar Kyat', 'K', 2),
  ('MNT', 'Mongolian Tugrik', '₮', 2),
  ('MOP', 'Macanese Pataca', 'MOP', 2),
  ('MRU', 'Mauritanian Ouguiya', 'MRU', 2),
  ('MUR', 'Mauritian Rupee', 'Rs', 2),
  ('MVR', 'Maldivian Rufiyaa', 'MVR', 2),
  ('MWK', 'Malawian Kwacha', 'MWK', 2),
  ('MXN', 'Mexican Peso', '$', 2),
  ('MYR', 'Malaysian Ringgit', 'RM', 2),
  ('MZN', 'Mozambican Metical', 'MZN', 2),
  ('NAD', 'Namibian Dollar', '$', 2),
  ('NGN', 'Nigerian Naira', '₦', 2),
  ('NIO', 'Nicaraguan Córdoba', 'C$', 2),
  ('NOK', 'Norwegian Krone', 'kr', 2),
  ('NPR', 'Nepalese Rupee', 'Rs', 2),
  ('NZD', 'New Zealand Dollar', '$', 2),
  ('OMR', 'Omani Rial', 'OMR', 3),
  ('PAB', 'Panamanian Balboa', 'PAB', 2),
  ('PEN', 'Peruvian Sol', 'PEN', 2),
  ('PGK', 'Papua New Guinean Kina', 'PGK', 2),
  ('PHP', 'Philippine Peso', '₱', 2),
  ('PKR', 'Pakistani Rupee', 'Rs', 2),
  ('PLN', 'Polish Zloty', 'zł', 2),
  ('PYG', 'Paraguayan Guarani', '₲', 0),
  ('QAR', 'Qatari Riyal', 'QAR', 2),
  ('RON', 'Romanian Leu', 'lei', 2),
  ('RSD', 'Serbian Dinar', 'RSD', 2),
  ('RUB', 'Russian Ruble', '₽', 2),
  ('RWF', 'Rwandan Franc', 'RF', 0),
  ('SAR', 'Saudi Riyal', 'SAR', 2),
  ('SBD', 'Solomon Islands Dollar', '$', 2),
  ('SCR', 'Seychellois Rupee', 'SCR', 2),
  ('SDG', 'Sudanese Pound', 'SDG', 2),
  ('SEK', 'Swedish Krona', 'kr', 2),
  ('SGD', 'Singapore Dollar', '$', 2),
  ('SHP', 'St. Helena Pound', '£', 2),
  ('SLE', 'Sierra Leonean Leone', 'SLE', 2),
  ('SOS', 'Somali Shilling', 'SOS', 2),
  ('SRD', 'Surinamese Dollar', '$', 2),
  ('SSP', 'South Sudanese Pound', '£', 2),
  ('STN', 'São Tomé & Príncipe Dobra', 'Db', 2),
  ('SYP', 'Syrian Pound', '£', 2),
  ('SZL', 'Swazi Lilangeni', 'SZL', 2),
  ('THB', 'Thai Baht', '฿', 2),
  ('TJS', 'Tajikistani Somoni', 'TJS', 2),
  ('TMT', 'Turkmenistani Manat', 'TMT', 2),
  ('TND', 'Tunisian Dinar', 'TND', 3),
  ('TOP', 'Tongan Paʻanga', 'T$', 2),
  ('TRY', 'Turkish Lira', '₺', 2),
  ('TTD', 'Trinidad & Tobago Dollar', '$', 2),
  ('TWD', 'New Taiwan Dollar', '$', 2),
  ('TZS', 'Tanzanian Shilling', 'TZS', 2),
  ('UAH', 'Ukrainian Hryvnia', '₴', 2),
  ('UGX', 'Ugandan Shilling', 'UGX', 0),
  ('USD', 'US Dollar', '$', 2),
  ('UYU', 'Uruguayan Peso', '$', 2),
  ('UZS', 'Uzbekistani Som', 'UZS', 2),
  ('VES', 'Venezuelan Bolívar', 'VES', 2),
  ('VND', 'Vietnamese Dong', '₫', 0),
  ('VUV', 'Vanuatu Vatu', 'VUV', 0),
  ('WST', 'Samoan Tala', 'WST', 2),
  ('XAF', 'Central African CFA Franc', 'FCFA', 0),
  ('XCD', 'East Caribbean Dollar', '$', 2),
  ('XCG', 'Caribbean guilder', 'Cg.', 2),
  ('XOF', 'West African CFA Franc', 'F CFA', 0),
  ('XPF', 'CFP Franc', 'CFPF', 0),
  ('YER', 'Yemeni Rial', 'YER', 2),
  ('ZAR', 'South African Rand', 'R', 2),
  ('ZMW', 'Zambian Kwacha', 'ZK', 2),
  ('ZWG', 'Zimbabwean Gold', 'ZWG', 2)
ON CONFLICT (code) DO NOTHING;

ALTER TABLE catalog.country ADD COLUMN timezone text;
INSERT INTO catalog.country (code, iso3, name, currency, timezone) VALUES
  ('AD', 'AND', 'Andorra', 'EUR', 'Europe/Andorra'),
  ('AE', 'ARE', 'United Arab Emirates', 'AED', 'Asia/Dubai'),
  ('AF', 'AFG', 'Afghanistan', 'AFN', 'Asia/Kabul'),
  ('AG', 'ATG', 'Antigua & Barbuda', 'XCD', 'America/Puerto_Rico'),
  ('AI', 'AIA', 'Anguilla', 'XCD', 'America/Puerto_Rico'),
  ('AL', 'ALB', 'Albania', 'ALL', 'Europe/Tirane'),
  ('AM', 'ARM', 'Armenia', 'AMD', 'Asia/Yerevan'),
  ('AO', 'AGO', 'Angola', 'AOA', 'Africa/Lagos'),
  ('AR', 'ARG', 'Argentina', 'ARS', 'America/Argentina/Buenos_Aires'),
  ('AS', 'ASM', 'American Samoa', 'USD', 'Pacific/Pago_Pago'),
  ('AT', 'AUT', 'Austria', 'EUR', 'Europe/Vienna'),
  ('AU', 'AUS', 'Australia', 'AUD', 'Australia/Sydney'),
  ('AW', 'ABW', 'Aruba', 'AWG', 'America/Puerto_Rico'),
  ('AX', 'ALA', 'Åland Islands', 'EUR', 'Europe/Helsinki'),
  ('AZ', 'AZE', 'Azerbaijan', 'AZN', 'Asia/Baku'),
  ('BA', 'BIH', 'Bosnia & Herzegovina', 'BAM', 'Europe/Belgrade'),
  ('BB', 'BRB', 'Barbados', 'BBD', 'America/Barbados'),
  ('BD', 'BGD', 'Bangladesh', 'BDT', 'Asia/Dhaka'),
  ('BE', 'BEL', 'Belgium', 'EUR', 'Europe/Brussels'),
  ('BF', 'BFA', 'Burkina Faso', 'XOF', 'Africa/Abidjan'),
  ('BG', 'BGR', 'Bulgaria', 'EUR', 'Europe/Sofia'),
  ('BH', 'BHR', 'Bahrain', 'BHD', 'Asia/Qatar'),
  ('BI', 'BDI', 'Burundi', 'BIF', 'Africa/Maputo'),
  ('BJ', 'BEN', 'Benin', 'XOF', 'Africa/Lagos'),
  ('BL', 'BLM', 'St. Barthélemy', 'EUR', 'America/Puerto_Rico'),
  ('BM', 'BMU', 'Bermuda', 'BMD', 'Atlantic/Bermuda'),
  ('BN', 'BRN', 'Brunei', 'BND', 'Asia/Kuching'),
  ('BO', 'BOL', 'Bolivia', 'BOB', 'America/La_Paz'),
  ('BQ', 'BES', 'Caribbean Netherlands', 'USD', 'America/Puerto_Rico'),
  ('BR', 'BRA', 'Brazil', 'BRL', 'America/Sao_Paulo'),
  ('BS', 'BHS', 'Bahamas', 'BSD', 'America/Toronto'),
  ('BT', 'BTN', 'Bhutan', 'BTN', 'Asia/Thimphu'),
  ('BW', 'BWA', 'Botswana', 'BWP', 'Africa/Maputo'),
  ('BY', 'BLR', 'Belarus', 'BYN', 'Europe/Minsk'),
  ('BZ', 'BLZ', 'Belize', 'BZD', 'America/Belize'),
  ('CA', 'CAN', 'Canada', 'CAD', 'America/Toronto'),
  ('CC', 'CCK', 'Cocos (Keeling) Islands', 'AUD', 'Asia/Yangon'),
  ('CD', 'COD', 'Congo - Kinshasa', 'CDF', 'Africa/Kinshasa'),
  ('CF', 'CAF', 'Central African Republic', 'XAF', 'Africa/Lagos'),
  ('CG', 'COG', 'Congo - Brazzaville', 'XAF', 'Africa/Lagos'),
  ('CH', 'CHE', 'Switzerland', 'CHF', 'Europe/Zurich'),
  ('CI', 'CIV', 'Côte d’Ivoire', 'XOF', 'Africa/Abidjan'),
  ('CK', 'COK', 'Cook Islands', 'NZD', 'Pacific/Rarotonga'),
  ('CL', 'CHL', 'Chile', 'CLP', 'America/Santiago'),
  ('CM', 'CMR', 'Cameroon', 'XAF', 'Africa/Lagos'),
  ('CN', 'CHN', 'China', 'CNY', 'Asia/Shanghai'),
  ('CO', 'COL', 'Colombia', 'COP', 'America/Bogota'),
  ('CR', 'CRI', 'Costa Rica', 'CRC', 'America/Costa_Rica'),
  ('CU', 'CUB', 'Cuba', 'CUP', 'America/Havana'),
  ('CV', 'CPV', 'Cape Verde', 'CVE', 'Atlantic/Cape_Verde'),
  ('CW', 'CUW', 'Curaçao', 'XCG', 'America/Puerto_Rico'),
  ('CX', 'CXR', 'Christmas Island', 'AUD', 'Asia/Bangkok'),
  ('CY', 'CYP', 'Cyprus', 'EUR', 'Asia/Nicosia'),
  ('CZ', 'CZE', 'Czechia', 'CZK', 'Europe/Prague'),
  ('DE', 'DEU', 'Germany', 'EUR', 'Europe/Berlin'),
  ('DJ', 'DJI', 'Djibouti', 'DJF', 'Africa/Nairobi'),
  ('DK', 'DNK', 'Denmark', 'DKK', 'Europe/Berlin'),
  ('DM', 'DMA', 'Dominica', 'XCD', 'America/Puerto_Rico'),
  ('DO', 'DOM', 'Dominican Republic', 'DOP', 'America/Santo_Domingo'),
  ('DZ', 'DZA', 'Algeria', 'DZD', 'Africa/Algiers'),
  ('EC', 'ECU', 'Ecuador', 'USD', 'America/Guayaquil'),
  ('EE', 'EST', 'Estonia', 'EUR', 'Europe/Tallinn'),
  ('EG', 'EGY', 'Egypt', 'EGP', 'Africa/Cairo'),
  ('EH', 'ESH', 'Western Sahara', 'MAD', 'Africa/El_Aaiun'),
  ('ER', 'ERI', 'Eritrea', 'ERN', 'Africa/Nairobi'),
  ('ES', 'ESP', 'Spain', 'EUR', 'Europe/Madrid'),
  ('ET', 'ETH', 'Ethiopia', 'ETB', 'Africa/Nairobi'),
  ('FI', 'FIN', 'Finland', 'EUR', 'Europe/Helsinki'),
  ('FJ', 'FJI', 'Fiji', 'FJD', 'Pacific/Fiji'),
  ('FK', 'FLK', 'Falkland Islands', 'FKP', 'Atlantic/Stanley'),
  ('FM', 'FSM', 'Micronesia', 'USD', 'Pacific/Pohnpei'),
  ('FO', 'FRO', 'Faroe Islands', 'DKK', 'Atlantic/Faroe'),
  ('FR', 'FRA', 'France', 'EUR', 'Europe/Paris'),
  ('GA', 'GAB', 'Gabon', 'XAF', 'Africa/Lagos'),
  ('GB', 'GBR', 'United Kingdom', 'GBP', 'Europe/London'),
  ('GD', 'GRD', 'Grenada', 'XCD', 'America/Puerto_Rico'),
  ('GE', 'GEO', 'Georgia', 'GEL', 'Asia/Tbilisi'),
  ('GF', 'GUF', 'French Guiana', 'EUR', 'America/Cayenne'),
  ('GG', 'GGY', 'Guernsey', 'GBP', 'Europe/London'),
  ('GH', 'GHA', 'Ghana', 'GHS', 'Africa/Abidjan'),
  ('GI', 'GIB', 'Gibraltar', 'GIP', 'Europe/Gibraltar'),
  ('GL', 'GRL', 'Greenland', 'DKK', 'America/Nuuk'),
  ('GM', 'GMB', 'Gambia', 'GMD', 'Africa/Abidjan'),
  ('GN', 'GIN', 'Guinea', 'GNF', 'Africa/Abidjan'),
  ('GP', 'GLP', 'Guadeloupe', 'EUR', 'America/Puerto_Rico'),
  ('GQ', 'GNQ', 'Equatorial Guinea', 'XAF', 'Africa/Lagos'),
  ('GR', 'GRC', 'Greece', 'EUR', 'Europe/Athens'),
  ('GT', 'GTM', 'Guatemala', 'GTQ', 'America/Guatemala'),
  ('GU', 'GUM', 'Guam', 'USD', 'Pacific/Guam'),
  ('GW', 'GNB', 'Guinea-Bissau', 'XOF', 'Africa/Bissau'),
  ('GY', 'GUY', 'Guyana', 'GYD', 'America/Guyana'),
  ('HK', 'HKG', 'Hong Kong SAR China', 'HKD', 'Asia/Hong_Kong'),
  ('HN', 'HND', 'Honduras', 'HNL', 'America/Tegucigalpa'),
  ('HR', 'HRV', 'Croatia', 'EUR', 'Europe/Belgrade'),
  ('HT', 'HTI', 'Haiti', 'HTG', 'America/Port-au-Prince'),
  ('HU', 'HUN', 'Hungary', 'HUF', 'Europe/Budapest'),
  ('ID', 'IDN', 'Indonesia', 'IDR', 'Asia/Jakarta'),
  ('IE', 'IRL', 'Ireland', 'EUR', 'Europe/Dublin'),
  ('IL', 'ISR', 'Israel', 'ILS', 'Asia/Jerusalem'),
  ('IM', 'IMN', 'Isle of Man', 'GBP', 'Europe/London'),
  ('IN', 'IND', 'India', 'INR', 'Asia/Kolkata'),
  ('IO', 'IOT', 'British Indian Ocean Territory', 'USD', 'Indian/Chagos'),
  ('IQ', 'IRQ', 'Iraq', 'IQD', 'Asia/Baghdad'),
  ('IR', 'IRN', 'Iran', 'IRR', 'Asia/Tehran'),
  ('IS', 'ISL', 'Iceland', 'ISK', 'Africa/Abidjan'),
  ('IT', 'ITA', 'Italy', 'EUR', 'Europe/Rome'),
  ('JE', 'JEY', 'Jersey', 'GBP', 'Europe/London'),
  ('JM', 'JAM', 'Jamaica', 'JMD', 'America/Jamaica'),
  ('JO', 'JOR', 'Jordan', 'JOD', 'Asia/Amman'),
  ('JP', 'JPN', 'Japan', 'JPY', 'Asia/Tokyo'),
  ('KE', 'KEN', 'Kenya', 'KES', 'Africa/Nairobi'),
  ('KG', 'KGZ', 'Kyrgyzstan', 'KGS', 'Asia/Bishkek'),
  ('KH', 'KHM', 'Cambodia', 'KHR', 'Asia/Bangkok'),
  ('KI', 'KIR', 'Kiribati', 'AUD', 'Pacific/Tarawa'),
  ('KM', 'COM', 'Comoros', 'KMF', 'Africa/Nairobi'),
  ('KN', 'KNA', 'St. Kitts & Nevis', 'XCD', 'America/Puerto_Rico'),
  ('KP', 'PRK', 'North Korea', 'KPW', 'Asia/Pyongyang'),
  ('KR', 'KOR', 'South Korea', 'KRW', 'Asia/Seoul'),
  ('KW', 'KWT', 'Kuwait', 'KWD', 'Asia/Riyadh'),
  ('KY', 'CYM', 'Cayman Islands', 'KYD', 'America/Panama'),
  ('KZ', 'KAZ', 'Kazakhstan', 'KZT', 'Asia/Almaty'),
  ('LA', 'LAO', 'Laos', 'LAK', 'Asia/Bangkok'),
  ('LB', 'LBN', 'Lebanon', 'LBP', 'Asia/Beirut'),
  ('LC', 'LCA', 'St. Lucia', 'XCD', 'America/Puerto_Rico'),
  ('LI', 'LIE', 'Liechtenstein', 'CHF', 'Europe/Zurich'),
  ('LK', 'LKA', 'Sri Lanka', 'LKR', 'Asia/Colombo'),
  ('LR', 'LBR', 'Liberia', 'LRD', 'Africa/Monrovia'),
  ('LS', 'LSO', 'Lesotho', 'LSL', 'Africa/Johannesburg'),
  ('LT', 'LTU', 'Lithuania', 'EUR', 'Europe/Vilnius'),
  ('LU', 'LUX', 'Luxembourg', 'EUR', 'Europe/Brussels'),
  ('LV', 'LVA', 'Latvia', 'EUR', 'Europe/Riga'),
  ('LY', 'LBY', 'Libya', 'LYD', 'Africa/Tripoli'),
  ('MA', 'MAR', 'Morocco', 'MAD', 'Africa/Casablanca'),
  ('MC', 'MCO', 'Monaco', 'EUR', 'Europe/Paris'),
  ('MD', 'MDA', 'Moldova', 'MDL', 'Europe/Chisinau'),
  ('ME', 'MNE', 'Montenegro', 'EUR', 'Europe/Belgrade'),
  ('MF', 'MAF', 'St. Martin', 'EUR', 'America/Puerto_Rico'),
  ('MG', 'MDG', 'Madagascar', 'MGA', 'Africa/Nairobi'),
  ('MH', 'MHL', 'Marshall Islands', 'USD', 'Pacific/Majuro'),
  ('MK', 'MKD', 'North Macedonia', 'MKD', 'Europe/Belgrade'),
  ('ML', 'MLI', 'Mali', 'XOF', 'Africa/Abidjan'),
  ('MM', 'MMR', 'Myanmar (Burma)', 'MMK', 'Asia/Yangon'),
  ('MN', 'MNG', 'Mongolia', 'MNT', 'Asia/Ulaanbaatar'),
  ('MO', 'MAC', 'Macao SAR China', 'MOP', 'Asia/Macau'),
  ('MP', 'MNP', 'Northern Mariana Islands', 'USD', 'Pacific/Guam'),
  ('MQ', 'MTQ', 'Martinique', 'EUR', 'America/Martinique'),
  ('MR', 'MRT', 'Mauritania', 'MRU', 'Africa/Abidjan'),
  ('MS', 'MSR', 'Montserrat', 'XCD', 'America/Puerto_Rico'),
  ('MT', 'MLT', 'Malta', 'EUR', 'Europe/Malta'),
  ('MU', 'MUS', 'Mauritius', 'MUR', 'Indian/Mauritius'),
  ('MV', 'MDV', 'Maldives', 'MVR', 'Indian/Maldives'),
  ('MW', 'MWI', 'Malawi', 'MWK', 'Africa/Maputo'),
  ('MX', 'MEX', 'Mexico', 'MXN', 'America/Mexico_City'),
  ('MY', 'MYS', 'Malaysia', 'MYR', 'Asia/Kuala_Lumpur'),
  ('MZ', 'MOZ', 'Mozambique', 'MZN', 'Africa/Maputo'),
  ('NA', 'NAM', 'Namibia', 'NAD', 'Africa/Windhoek'),
  ('NC', 'NCL', 'New Caledonia', 'XPF', 'Pacific/Noumea'),
  ('NE', 'NER', 'Niger', 'XOF', 'Africa/Lagos'),
  ('NF', 'NFK', 'Norfolk Island', 'AUD', 'Pacific/Norfolk'),
  ('NG', 'NGA', 'Nigeria', 'NGN', 'Africa/Lagos'),
  ('NI', 'NIC', 'Nicaragua', 'NIO', 'America/Managua'),
  ('NL', 'NLD', 'Netherlands', 'EUR', 'Europe/Brussels'),
  ('NO', 'NOR', 'Norway', 'NOK', 'Europe/Berlin'),
  ('NP', 'NPL', 'Nepal', 'NPR', 'Asia/Kathmandu'),
  ('NR', 'NRU', 'Nauru', 'AUD', 'Pacific/Nauru'),
  ('NU', 'NIU', 'Niue', 'NZD', 'Pacific/Niue'),
  ('NZ', 'NZL', 'New Zealand', 'NZD', 'Pacific/Auckland'),
  ('OM', 'OMN', 'Oman', 'OMR', 'Asia/Dubai'),
  ('PA', 'PAN', 'Panama', 'PAB', 'America/Panama'),
  ('PE', 'PER', 'Peru', 'PEN', 'America/Lima'),
  ('PF', 'PYF', 'French Polynesia', 'XPF', 'Pacific/Tahiti'),
  ('PG', 'PNG', 'Papua New Guinea', 'PGK', 'Pacific/Port_Moresby'),
  ('PH', 'PHL', 'Philippines', 'PHP', 'Asia/Manila'),
  ('PK', 'PAK', 'Pakistan', 'PKR', 'Asia/Karachi'),
  ('PL', 'POL', 'Poland', 'PLN', 'Europe/Warsaw'),
  ('PM', 'SPM', 'St. Pierre & Miquelon', 'EUR', 'America/Miquelon'),
  ('PR', 'PRI', 'Puerto Rico', 'USD', 'America/Puerto_Rico'),
  ('PS', 'PSE', 'Palestinian Territories', 'ILS', 'Asia/Hebron'),
  ('PT', 'PRT', 'Portugal', 'EUR', 'Europe/Lisbon'),
  ('PW', 'PLW', 'Palau', 'USD', 'Pacific/Palau'),
  ('PY', 'PRY', 'Paraguay', 'PYG', 'America/Asuncion'),
  ('QA', 'QAT', 'Qatar', 'QAR', 'Asia/Qatar'),
  ('RE', 'REU', 'Réunion', 'EUR', 'Asia/Dubai'),
  ('RO', 'ROU', 'Romania', 'RON', 'Europe/Bucharest'),
  ('RS', 'SRB', 'Serbia', 'RSD', 'Europe/Belgrade'),
  ('RU', 'RUS', 'Russia', 'RUB', 'Europe/Moscow'),
  ('RW', 'RWA', 'Rwanda', 'RWF', 'Africa/Maputo'),
  ('SA', 'SAU', 'Saudi Arabia', 'SAR', 'Asia/Riyadh'),
  ('SB', 'SLB', 'Solomon Islands', 'SBD', 'Pacific/Guadalcanal'),
  ('SC', 'SYC', 'Seychelles', 'SCR', 'Asia/Dubai'),
  ('SD', 'SDN', 'Sudan', 'SDG', 'Africa/Khartoum'),
  ('SE', 'SWE', 'Sweden', 'SEK', 'Europe/Berlin'),
  ('SG', 'SGP', 'Singapore', 'SGD', 'Asia/Singapore'),
  ('SH', 'SHN', 'St. Helena', 'SHP', 'Africa/Abidjan'),
  ('SI', 'SVN', 'Slovenia', 'EUR', 'Europe/Belgrade'),
  ('SJ', 'SJM', 'Svalbard & Jan Mayen', 'NOK', 'Europe/Berlin'),
  ('SK', 'SVK', 'Slovakia', 'EUR', 'Europe/Prague'),
  ('SL', 'SLE', 'Sierra Leone', 'SLE', 'Africa/Abidjan'),
  ('SM', 'SMR', 'San Marino', 'EUR', 'Europe/Rome'),
  ('SN', 'SEN', 'Senegal', 'XOF', 'Africa/Abidjan'),
  ('SO', 'SOM', 'Somalia', 'SOS', 'Africa/Nairobi'),
  ('SR', 'SUR', 'Suriname', 'SRD', 'America/Paramaribo'),
  ('SS', 'SSD', 'South Sudan', 'SSP', 'Africa/Juba'),
  ('ST', 'STP', 'São Tomé & Príncipe', 'STN', 'Africa/Sao_Tome'),
  ('SV', 'SLV', 'El Salvador', 'USD', 'America/El_Salvador'),
  ('SX', 'SXM', 'Sint Maarten', 'XCG', 'America/Puerto_Rico'),
  ('SY', 'SYR', 'Syria', 'SYP', 'Asia/Damascus'),
  ('SZ', 'SWZ', 'Eswatini', 'SZL', 'Africa/Johannesburg'),
  ('TC', 'TCA', 'Turks & Caicos Islands', 'USD', 'America/Grand_Turk'),
  ('TD', 'TCD', 'Chad', 'XAF', 'Africa/Ndjamena'),
  ('TG', 'TGO', 'Togo', 'XOF', 'Africa/Abidjan'),
  ('TH', 'THA', 'Thailand', 'THB', 'Asia/Bangkok'),
  ('TJ', 'TJK', 'Tajikistan', 'TJS', 'Asia/Dushanbe'),
  ('TK', 'TKL', 'Tokelau', 'NZD', 'Pacific/Fakaofo'),
  ('TL', 'TLS', 'Timor-Leste', 'USD', 'Asia/Dili'),
  ('TM', 'TKM', 'Turkmenistan', 'TMT', 'Asia/Ashgabat'),
  ('TN', 'TUN', 'Tunisia', 'TND', 'Africa/Tunis'),
  ('TO', 'TON', 'Tonga', 'TOP', 'Pacific/Tongatapu'),
  ('TR', 'TUR', 'Türkiye', 'TRY', 'Europe/Istanbul'),
  ('TT', 'TTO', 'Trinidad & Tobago', 'TTD', 'America/Puerto_Rico'),
  ('TV', 'TUV', 'Tuvalu', 'AUD', 'Pacific/Tarawa'),
  ('TW', 'TWN', 'Taiwan', 'TWD', 'Asia/Taipei'),
  ('TZ', 'TZA', 'Tanzania', 'TZS', 'Africa/Nairobi'),
  ('UA', 'UKR', 'Ukraine', 'UAH', 'Europe/Kyiv'),
  ('UG', 'UGA', 'Uganda', 'UGX', 'Africa/Nairobi'),
  ('US', 'USA', 'United States', 'USD', 'America/New_York'),
  ('UY', 'URY', 'Uruguay', 'UYU', 'America/Montevideo'),
  ('UZ', 'UZB', 'Uzbekistan', 'UZS', 'Asia/Tashkent'),
  ('VA', 'VAT', 'Vatican City', 'EUR', 'Europe/Rome'),
  ('VC', 'VCT', 'St. Vincent & Grenadines', 'XCD', 'America/Puerto_Rico'),
  ('VE', 'VEN', 'Venezuela', 'VES', 'America/Caracas'),
  ('VG', 'VGB', 'British Virgin Islands', 'USD', 'America/Puerto_Rico'),
  ('VI', 'VIR', 'U.S. Virgin Islands', 'USD', 'America/Puerto_Rico'),
  ('VN', 'VNM', 'Vietnam', 'VND', 'Asia/Ho_Chi_Minh'),
  ('VU', 'VUT', 'Vanuatu', 'VUV', 'Pacific/Efate'),
  ('WF', 'WLF', 'Wallis & Futuna', 'XPF', 'Pacific/Tarawa'),
  ('WS', 'WSM', 'Samoa', 'WST', 'Pacific/Apia'),
  ('YE', 'YEM', 'Yemen', 'YER', 'Asia/Riyadh'),
  ('YT', 'MYT', 'Mayotte', 'EUR', 'Africa/Nairobi'),
  ('ZA', 'ZAF', 'South Africa', 'ZAR', 'Africa/Johannesburg'),
  ('ZM', 'ZMB', 'Zambia', 'ZMW', 'Africa/Maputo'),
  ('ZW', 'ZWE', 'Zimbabwe', 'ZWG', 'Africa/Maputo')
ON CONFLICT (code) DO UPDATE SET timezone = EXCLUDED.timezone, iso3 = coalesce(country.iso3, EXCLUDED.iso3);
UPDATE catalog.country SET timezone = 'UTC' WHERE timezone IS NULL;
ALTER TABLE catalog.country ALTER COLUMN timezone SET DEFAULT 'UTC', ALTER COLUMN timezone SET NOT NULL;
COMMENT ON COLUMN catalog.country.timezone IS 'Time zone a new bank here starts with. Where a country has several: that of its main financial centre.';

-- The six from before have their rules already, or get them from db/reference on a new database.
INSERT INTO catalog.market_rule (country, status, locale, notes)
SELECT c.code, 'draft', 'en-' || c.code, 'Not set up yet.' FROM catalog.country c
 WHERE c.code NOT IN ('MU', 'IN', 'KE', 'SG', 'ZA', 'GB') ON CONFLICT (country) DO NOTHING;

-- ---------------------------------------------------------------- 2. a bank's time
ALTER TABLE institution.institution ALTER COLUMN timezone DROP DEFAULT;
CREATE FUNCTION institution.start_in_own_time() RETURNS trigger
  LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
  IF NEW.timezone IS NULL THEN
    SELECT c.timezone INTO NEW.timezone FROM catalog.country c WHERE upper(btrim(NEW.country)) IN (c.code::text, c.iso3::text);
    NEW.timezone := coalesce(NEW.timezone, 'UTC');
  END IF;
  PERFORM now() AT TIME ZONE NEW.timezone;   -- a zone that doesn't exist stops here, not in every deadline
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION institution.start_in_own_time() FROM PUBLIC;
CREATE TRIGGER start_in_own_time BEFORE INSERT OR UPDATE OF timezone ON institution.institution
  FOR EACH ROW EXECUTE FUNCTION institution.start_in_own_time();

CREATE FUNCTION institution.today(p_institution uuid) RETURNS date
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT (now() AT TIME ZONE coalesce((SELECT i.timezone FROM institution.institution i WHERE i.id = p_institution), 'UTC'))::date
$$;
CREATE FUNCTION institution.home_currency(p_institution uuid) RETURNS text
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT c.currency::text FROM catalog.country c WHERE c.code = institution.home_market(p_institution)
$$;
CREATE FUNCTION catalog.decimals(p_currency text) RETURNS integer
  LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT c.decimal_places::integer FROM catalog.currency c WHERE c.code = p_currency), 2)
$$;
REVOKE ALL ON FUNCTION institution.today(uuid), institution.home_currency(uuid), catalog.decimals(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION institution.today(uuid), institution.home_currency(uuid), catalog.decimals(text) TO authenticated, portal_service;

-- ---------------------------------------------------------------- 3. documents per country
ALTER TABLE institution.doc_type ADD COLUMN countries text[]
  CHECK (countries IS NULL OR (cardinality(countries) > 0 AND array_to_string(countries, ',') ~ '^[A-Z]{2}(,[A-Z]{2})*$'));
COMMENT ON COLUMN institution.doc_type.countries IS 'Countries whose banks must hold it. Null: every country.';
UPDATE institution.doc_type SET countries = '{MU}' WHERE code IN ('bom_approval', 'fsc_license');

-- ---------------------------------------------------------------- 4. the functions that assumed Mauritius
DO $mig$
DECLARE fn regprocedure;
BEGIN
  PERFORM pg_temp.patch_147('institution.required_doc_types(uuid)'::regprocedure,
    '(dt.applies_to is null or i.institution_type = any (dt.applies_to))',
    '(dt.applies_to is null or i.institution_type = any (dt.applies_to))
     and (dt.countries is null or institution.home_market(i.id)::text = any (dt.countries))');

  SELECT p.oid::regprocedure INTO STRICT fn FROM pg_proc p WHERE p.proname = 'record_loan_booking' AND p.pronamespace = 'marketplace'::regnamespace;
  PERFORM pg_temp.patch_147(fn, '(now() at time zone ''Indian/Mauritius'')::date', 'institution.today(p_institution_id)');
  PERFORM pg_temp.patch_147('marketplace.record_booking_closure(uuid,uuid,date,text,text,uuid,uuid)'::regprocedure,
    '(now() at time zone ''Indian/Mauritius'')::date', 'institution.today(p_institution_id)');
  PERFORM pg_temp.patch_147('marketplace.booking_fee_inputs(uuid,uuid)'::regprocedure,
    '(now() at time zone ''Indian/Mauritius'')::date', 'institution.today(p_institution_id)');
  PERFORM pg_temp.patch_147('marketplace.accept_bid(uuid,uuid,uuid,jsonb)'::regprocedure,
    '(select i.answer_days from institution.institution i where i.id = v_inst_id))',
    '(select i.answer_days from institution.institution i where i.id = v_inst_id),
                             (select i.timezone from institution.institution i where i.id = v_inst_id))');

  -- A fee for every bank stays in rupees; one for a bank is in what that bank works in.
  SELECT p.oid::regprocedure INTO STRICT fn FROM pg_proc p WHERE p.proname = 'set_commission_rule' AND p.pronamespace = 'billing'::regnamespace;
  PERFORM pg_temp.patch_147(fn, 'command_id, set_by, approved_by)', 'command_id, set_by, approved_by, currency)');
  PERFORM pg_temp.patch_147(fn, 'p_command_id, p_maker, p_checker)', 'p_command_id, p_maker, p_checker, coalesce(institution.home_currency(p_institution_id), ''MUR''))');
END $mig$;

-- ---------------------------------------------------------------- 5. as many decimals as the currency has
DO $mig$
DECLARE d text := pg_get_functiondef('marketplace.bid_quote(text,numeric,numeric,integer,jsonb,text)'::regprocedure);
BEGIN
  d := replace(d, 'p_apr_method text)', 'p_apr_method text, p_decimals integer)');
  IF (length(d) - length(replace(d, ', 2)', ''))) / 4 <> 4 THEN RAISE EXCEPTION '147: bid_quote is not as expected'; END IF;
  EXECUTE replace(d, ', 2)', ', p_decimals)');
END $mig$;
REVOKE ALL ON FUNCTION marketplace.bid_quote(text, numeric, numeric, integer, jsonb, text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION marketplace.bid_quote(text, numeric, numeric, integer, jsonb, text, integer) TO authenticated, portal_service;
DO $mig$
DECLARE fn regprocedure := 'marketplace.bid_terms(uuid,uuid,numeric,text,numeric,integer,jsonb)'::regprocedure;
BEGIN
  PERFORM pg_temp.patch_147('marketplace.bid_problem(uuid,text,jsonb,uuid)'::regprocedure,
    'coalesce(m.apr_method, ''nominal''));', 'coalesce(m.apr_method, ''nominal''), catalog.decimals(r.currency));');
  PERFORM pg_temp.patch_147(fn, 'select rq.country, p.pricing,', 'select rq.country, rq.currency, p.pricing,');
  PERFORM pg_temp.patch_147(fn, 'coalesce(r.apr_method, ''nominal''));', 'coalesce(r.apr_method, ''nominal''), catalog.decimals(r.currency));');
END $mig$;
DROP FUNCTION marketplace.bid_quote(text, numeric, numeric, integer, jsonb, text);
