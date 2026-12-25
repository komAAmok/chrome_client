"""Capture-derived Chromium family profiles; Chrome's evidence path is separate.

No values are inherited from a same-major Chrome row. Unobserved runtime policies
use the Core defaults and are reported as such, rather than attributed to Edge.
"""
import base64
import hashlib
import importlib.util
import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
CAPTURES = ROOT / 'profiles/family_captures'
HEADER = ROOT / 'core/source/minicronet/family_profiles_generated.h'
PROTOCOLS = ('h1', 'h2', 'h3')
PLATFORMS = {'windows': 1, 'macos': 2, 'linux': 3}
# Brave v1.39.111 reduce_language_navigation_throttle.cc uses six suffixes;
# v1.44.112 brave_reduce_language_network_delegate_helper.cc uses five.
# Finite-domain q values may repeat. The language and the ordered header block
# remain stable and are checked independently below.
LANGUAGE_SUFFIXES = {
    'brave-single-v1': [';q=0.5', ';q=0.6', ';q=0.7', ';q=0.8', ';q=0.9', ''],
    'brave-base-v2': [';q=0.5', ';q=0.6', ';q=0.7', ';q=0.8', ';q=0.9'],
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def grease(n):
    return n <= 65535 and n & 0x0f0f == 0x0a0a


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def codebooks():
    spec = importlib.util.spec_from_file_location('chrome_generator', ROOT / 'tools/generate-profile-table.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CODEBOOKS


BOOKS = codebooks()
SIGS = dict(BOOKS['signature_algorithms'], ecdsa_secp384r1_sha384=0x0503,
            rsa_pkcs1_sha512=0x0601, rsa_pkcs1_sha1=0x0201)


def number(value, book):
    if value in book:
        return book[value]
    if value.startswith('TLS_GREASE'):
        return 0x0a0a
    if re.fullmatch(r'0x[0-9a-fA-F]+', value):
        return int(value, 16)
    match = re.search(r'\((\d+)\)$', value)
    require(match is not None, 'unknown numeric identifier: ' + value)
    return int(match.group(1))


def ext_id(entry):
    if 'id' in entry:
        return entry['id']
    name = entry['name']
    match = re.search(r'\((0x[0-9a-fA-F]+|\d+)\)$', name)
    require(match is not None, 'unknown extension: ' + name)
    return int(match.group(1), 16 if match.group(1).startswith('0x') else 10)


def extension(data, ident):
    return next((e for e in data['tls']['extensions'] if ext_id(e) == ident), {})


def clean(values):
    return [n for n in values if not grease(n)]


def tls_projection(data, protocol):
    tls = data['tls']
    ext = [ext_id(e) for e in tls['extensions']]
    require(len(ext) == len(set(ext)), 'duplicate extension IDs')
    if protocol == 'h3':
        return {'ciphers': [v['id'] for v in tls['cipher_suites']],
                'extensions': sorted(clean(ext)),
                'groups': [v['id'] for v in extension(data, 10)['data']],
                'shares': [v['id'] for v in extension(data, 51)['data']],
                'signatures': [v['id'] for v in extension(data, 13)['data']],
                'versions': extension(data, 43)['data']}
    versions = {'TLS 1.0': 0x0301, 'TLS 1.1': 0x0302, 'TLS 1.2': 0x0303, 'TLS 1.3': 0x0304}
    shares = [number(k, BOOKS['curves']) for row in extension(data, 51)['shared_keys'] for k in row]
    return {'ciphers': clean([number(v, BOOKS['cipher_suites']) for v in tls['ciphers']]),
            'extensions': sorted(n for n in clean(ext) if n != 21),
            'groups': clean([number(v, BOOKS['curves']) for v in extension(data, 10)['supported_groups']]),
            'shares': clean(shares),
            'signatures': clean([number(v, SIGS) for v in extension(data, 13)['signature_algorithms']]),
            'versions': [versions[v] for v in extension(data, 43)['versions'] if 'GREASE' not in v],
            'grease_signatures': any(grease(number(v, SIGS)) for v in extension(data, 13)['signature_algorithms'])}


def headers(data, protocol):
    if protocol == 'h1':
        lines = data['http1']['headers']
    else:
        frames = data['http2']['sent_frames']
        lines = next(f['headers'] for f in frames if f['frame_type'] == 'HEADERS')
    pairs = []
    for line in lines:
        if line.startswith(':'):
            continue
        name, sep, value = line.partition(': ')
        require(bool(sep), 'malformed captured header')
        if name.lower() not in ('host', 'connection', 'priority'):
            pairs.append([name, value])
    require(len({n.lower() for n, _ in pairs}) == len(pairs), 'duplicate wire header')
    return pairs


def stable(values, label):
    require(len({canonical(v) for v in values}) == 1, label + ' differs between connections')
    return values[0]


def header_projection(records, protocol, policy):
    blocks = [headers(record, protocol) for record in records]
    observed = []
    if policy is not None:
        for block in blocks:
            fields = [pair for pair in block if pair[0].lower() == 'accept-language']
            require(len(fields) == 1, 'randomized Accept-Language is missing')
            pair = fields[0]
            value = pair[1]
            base, sep, q = value.partition(';q=')
            language = r'[A-Za-z]{2,3}(?:-[A-Za-z0-9]+)*'
            pattern = language if policy == 'brave-single-v1' else language + r'(?:,[A-Za-z]{2,3})?'
            require(re.fullmatch(pattern, base), 'randomized language syntax mismatch')
            if ',' in base:
                require(base.split(',')[0].split('-')[0] == base.split(',')[1],
                        'randomized base language mismatch')
            require((sep + q) in LANGUAGE_SUFFIXES[policy], 'randomized language q outside source range')
            observed.append(value)
            pair[1] = base
    return stable(blocks, protocol + ': ordered headers'), observed


def entropy(values, label, byte_count=None):
    require(len(set(values)) == 6, label + ' repeats or is missing')
    for value in values:
        require(isinstance(value, str) and bool(re.fullmatch('[0-9a-fA-F]+', value)), label + ' is not hex')
        require(len(value) % 2 == 0 and (byte_count is None or len(value) == byte_count * 2), label + ' has invalid length')


def analyze(cell):
    meta = json.loads((cell / 'meta.json').read_text())
    family, major, platform = cell.parts[-3:]
    require(re.fullmatch('[a-z][a-z0-9]*', family) and family != 'chrome', 'invalid family or protected Chrome family')
    require(major.isdigit() and str(int(major)) == major and platform in PLATFORMS, 'invalid matrix key')
    require((meta['family'], str(meta['major']), meta['platform']) == (family, major, platform), 'meta/matrix key mismatch')
    schema = meta.get('schema')
    require(schema in (1, 2), 'unsupported family capture schema')
    require(isinstance(meta['product_version'], str) and
            re.fullmatch(r'\d+(?:\.\d+){1,3}', meta['product_version']),
            'invalid collector product version')
    if schema == 1:
        require(meta['product_version'].split('.')[0] == major, 'product version mismatch')
    else:
        require(meta.get('major_source') == 'chromium', 'schema 2 requires a Chromium major')
    language_policy = meta.get('accept_language_randomization')
    require(language_policy is None or
            (schema == 2 and family == 'brave' and language_policy in LANGUAGE_SUFFIXES),
            'unsupported Accept-Language randomization policy')
    rows, reports = {}, {}
    product_token = meta.get('product_ua_token')
    require((schema == 2 and product_token is None) or
            (isinstance(product_token, str) and
             re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]*/', product_token)),
            'meta.product_ua_token must be an explicit product UA token ending in /')
    ua_pattern = r'(?:^|\s)' + re.escape('Chrome/' if schema == 2 else product_token)
    ua_pattern += re.escape(major) + r'\.\d+(?:\.\d+){0,2}(?:\s|$)'
    platform_marker = {'windows': 'Windows NT', 'linux': 'X11; Linux', 'macos': 'Macintosh;'}[platform]
    for proto in PROTOCOLS:
        path = cell / proto / 'captures.json'
        raw = path.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == meta['captures_sha256'][proto], proto + ': capture hash mismatch')
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
        require(len(records) == 6 and all(isinstance(r, dict) for r in records), proto + ': six connections required')
        require(len({canonical(r) for r in records}) == 6, proto + ': duplicate records')
        for r in records:
            require(re.search(ua_pattern, r['user_agent']) and
                    platform_marker in r['user_agent'], proto + ': family/major/platform UA mismatch')
            if schema == 2 and product_token is not None:
                require(re.search(r'(?:^|\s)' + re.escape(product_token + meta['product_version']) +
                                  r'(?:\s|$)', r['user_agent']),
                        proto + ': product version UA mismatch')
            if proto != 'h3':
                require(r['http_version'] == ('HTTP/1.1' if proto == 'h1' else 'h2'), 'protocol mismatch')
        projection = stable([tls_projection(r, proto) for r in records], proto + ': TLS stable fields')
        entropy([r['tls']['random' if proto == 'h3' else 'client_random'] for r in records], proto + ': client_random', 32)
        if proto != 'h3':
            entropy([r['tls']['session_id'] for r in records], proto + ': session_id', 32)
            projection['headers'], observed_languages = header_projection(records, proto, language_policy)
            if language_policy is not None:
                projection['observed_accept_languages'] = observed_languages
            require(dict((n.lower(), v) for n, v in projection['headers']).get('user-agent') == records[0]['user_agent'], 'wire UA mismatch')
            orders = [clean([ext_id(e) for e in r['tls']['extensions'] if ext_id(e) != 21]) for r in records]
            projection['random_extension_order'] = len({canonical(o) for o in orders}) > 1
            require(len({canonical(o) for o in orders}) in (1, 6), proto + ': repeated partial extension permutation')
            if proto == 'h2':
                frames = [r['http2']['sent_frames'] for r in records]
                projection['settings'] = stable([next(f['settings'] for f in fs if f['frame_type'] == 'SETTINGS') for fs in frames], 'H2 SETTINGS')
                projection['window_increment'] = stable([next(f['increment'] for f in fs if f['frame_type'] == 'WINDOW_UPDATE') for fs in frames], 'H2 WINDOW_UPDATE')
                projection['priority'] = stable([next(f for f in fs if f['frame_type'] == 'HEADERS').get('priority') for fs in frames], 'H2 priority')
        else:
            # Schemas 1/2 record DCID but not SCID or the request's encoded H3
            # HEADERS block. Presence of a similarly named synthesized field
            # cannot upgrade an unobserved property; a future collector needs
            # a separately reviewed schema before the gate can call it observed.
            require(all('scid' not in r.get('quic', {}) for r in records),
                    'family capture schemas 1/2 cannot attest H3 SCID')
            require(all(not any(frame.get('name') == 'HEADERS'
                                for frame in r.get('http3', [])) for r in records),
                    'family capture schemas 1/2 cannot attest H3 request header wire order')
            entropy([r['quic']['dcid'] for r in records], 'H3 DCID')
            projection['transport'] = stable([r['quic']['transport_parameters'] for r in records], 'QUIC parameters')
            projection['settings'] = stable([[[s['id'], s['value']] for f in r['http3'] if f['name'] == 'SETTINGS' for s in f['settings'] if s['name'] != 'GREASE'] for r in records], 'H3 SETTINGS')
            # Only explicit collector fields qualify as observed; map keys never prove wire order.
            projection['quic_orig'] = stable([any(p.get('raw') == 'T1JJRw==' for p in r['reproduction']['quic']['transport_params'] if p['id'] == 12584) for r in records], 'QUIC ORIG')
            projection['legacy_version_information'] = stable([any(p['id'] == 0x4752 for p in r['reproduction']['quic']['transport_params']) for r in records], 'QUIC legacy version information')
        rows[proto] = projection
        reports[proto] = {'count': 6, 'sha256': hashlib.sha256(raw).hexdigest(), 'stable': projection,
                          'unobserved': ([field for field, observed in
                                         (('SCID', False),
                                          ('request_header_wire_order', False))] if proto == 'h3' else []),
                          'conditional': ['ClientHello padding (extension 21)'] if proto != 'h3' else []}
    h1, h2, h3 = [rows[p] for p in PROTOCOLS]
    if language_policy is not None:
        require(len(set(h1['observed_accept_languages'] + h2['observed_accept_languages'])) > 1,
                'declared Accept-Language variability was not observed')
    h1_header_block = [(name.lower(), value) for name, value in h1['headers']]
    h2_header_block = [(name.lower(), value) for name, value in h2['headers']]
    require(h1_header_block == h2_header_block,
            'H1/H2 request header names, values or order differ beyond Core capability')
    for field in ('ciphers', 'groups', 'shares', 'signatures', 'versions', 'grease_signatures', 'random_extension_order'):
        require(h1[field] == h2[field], 'Core cannot express protocol-dependent ' + field)
    require(set(h2['extensions']) - set(h1['extensions']) in ({17513}, {17613}), 'H1/H2 differ beyond ALPS')
    require(set(h1['extensions']) - set(h2['extensions']) == set(), 'H1-only TLS extensions unsupported')
    require(51764 not in h2['extensions'], 'trust-anchor payload parser not registered for this family')
    require(h2['settings'] in (['HEADER_TABLE_SIZE = 65536', 'ENABLE_PUSH = 0', 'MAX_CONCURRENT_STREAMS = 1000', 'INITIAL_WINDOW_SIZE = 6291456', 'MAX_HEADER_LIST_SIZE = 262144'], ['HEADER_TABLE_SIZE = 65536', 'MAX_CONCURRENT_STREAMS = 1000', 'INITIAL_WINDOW_SIZE = 6291456', 'MAX_HEADER_LIST_SIZE = 262144'], ['HEADER_TABLE_SIZE = 65536', 'ENABLE_PUSH = 0', 'INITIAL_WINDOW_SIZE = 6291456', 'MAX_HEADER_LIST_SIZE = 262144']), 'H2 settings outside Core capability')
    require(h2['window_increment'] == 15663105, 'H2 connection window outside Core capability')
    require(h3['settings'] in ([[1, 65536], [6, 262144], [7, 100]],
                               [[1, 65536], [6, 262144], [7, 100], [51, 1]]),
            'H3 SETTINGS missing or outside Core capability')
    require(h1['shares'] == h1['groups'][:len(h1['shares'])], 'key shares not a prefix of groups')
    # QUIC's native TLS 1.3 cipher advertisement cannot reproduce duplicate IDs.
    h3_reasons = []
    if h3['ciphers'] != [0x1301, 0x1302, 0x1303]:
        h3_reasons.append('captured QUIC cipher list differs from native TLS 1.3 advertisement (including duplicates)')
    # The Core does not emit the historical user_agent transport parameter.
    if any(p['id'] == 0x3129 for p in json.loads((cell / 'h3/captures.json').read_text().splitlines()[0])['reproduction']['quic']['transport_params']):
        h3_reasons.append('historical QUIC user_agent transport parameter is not implemented by the Core')
    require(h3['groups'] == h1['groups'] and h3['shares'] == h1['shares'], 'H3 groups/shares outside Core capability')
    ident = family + '_' + major
    result = {'id': ident, 'platform': platform, 'headers': h1['headers'],
              'priority': any(n.lower() == 'priority' for r in [json.loads((cell / 'h2/captures.json').read_text().splitlines()[0])] for f in r['http2']['sent_frames'] if f['frame_type'] == 'HEADERS' for n in [line.partition(': ')[0] for line in f['headers']]),
              'h3_supported': not h3_reasons, 'h3_unavailable_reasons': h3_reasons,
              'evidence': 'capture-derived', 'protocols': reports,
              'unobserved_runtime_policies': ['TCP/proxy socket-pool randomization (Core default: false)', 'default QUIC attempt policy (Core default: false)', 'IPv6 temporary address changes (Core default: false)']}
    if schema == 2:
        result['identity'] = {'major_source': 'chromium',
                              'product_version': meta['product_version'],
                              'family_source': 'collector label',
                              'unobserved': ['product version on the wire']}
        if product_token is None:
            result['identity']['unobserved'].append('family UA product token')
    if language_policy is not None:
        result['language_randomization'] = {
            'kind': language_policy,
            'base': next(v for n, v in h1['headers'] if n.lower() == 'accept-language'),
            'suffixes': LANGUAGE_SUFFIXES[language_policy],
            'scope': 'Engine and request URL eTLD+1 (captured navigation context)',
            'unobserved': ['original Brave session seed', 'subresource top-frame site'],
        }
    return result


def load_cells(root=CAPTURES):
    cells = sorted(root.glob('*/*/*/meta.json'))
    require(bool(cells), 'no family capture cells')
    return [analyze(path.parent) for path in cells]


def generate(cells):
    out = ['// Generated by tools/generate-family-profiles.py; Chrome table is unchanged.',
           '#ifndef MINICRONET_FAMILY_PROFILES_GENERATED_H_', '#define MINICRONET_FAMILY_PROFILES_GENERATED_H_',
           '#include "minicronet/profile_table_generated.h"', 'namespace minicronet {',
           'struct FamilyProfile {', '  RuntimeProfileData runtime;', '  int platform;',
           '  BrowserHeaderSet headers;',
           '  const char* language_base;',
           '  base::span<const char* const> language_suffixes;', '};']
    for policy, suffixes in LANGUAGE_SUFFIXES.items():
        out.append('inline constexpr const char* %s[] = {%s};' %
                   (policy.replace('-', '_'), ','.join(json.dumps(value) for value in suffixes)))
    arrays = {}
    def array(values):
        key = tuple(values)
        if key not in arrays:
            name = 'family_values_' + str(len(arrays))
            arrays[key] = name
            out.append('inline constexpr uint16_t %s[] = {%s};' % (name, ','.join(str(n) for n in values)))
        return 'base::span(%s)' % arrays[key]
    entries, catalog = [], []
    for index, cell in enumerate(cells):
        h1, h2, h3 = [cell['protocols'][p]['stable'] for p in PROTOCOLS]
        fields = {'id': json.dumps(cell['id']), 'cipher_suites': array([0x0a0a] + h1['ciphers']),
                  'curves': array(h1['groups']), 'key_share_count': str(len(h1['shares'])),
                  'signature_algorithms': array(h1['signatures']), 'tls_extension_ids': array(h2['extensions']),
                  'tls_extension_order_policy': 'RuntimeProfileData::TlsExtensionOrderPolicy::' + ('kBoringSslRandomFisherYates' if h1['random_extension_order'] else 'kBoringSslNative'),
                  'tls_grease_enabled': True, 'tls_grease_per_connection': True,
                  'grease_signature_algorithms': h1['grease_signatures'], 'ech_enabled': 65037 in h2['extensions'],
                  'use_new_alps_codepoint': 17613 in h2['extensions'],
                  'send_http2_enable_push_setting': 'ENABLE_PUSH = 0' in h2['settings'],
                  'send_http2_max_concurrent_streams': 'MAX_CONCURRENT_STREAMS = 1000' in h2['settings'],
                  'send_priority_header': cell['priority'], 'send_quic_orig': h3['quic_orig'],
                  'send_quic_legacy_version_information': h3['legacy_version_information'],
                  'advertise_h3_datagram': [51, 1] in h3['settings'], 'h3_supported': cell['h3_supported'],
                  'tls_version_min': str(min(h1['versions'])), 'tls_version_max': str(max(h1['versions'])),
                  'enable_quic': cell['h3_supported'], 'client_hello_padding_enabled': True,
                  'network_feature_flags': '1', 'wire_verified': False}
        name = 'family_headers_' + str(index)
        out.append('inline constexpr BrowserHeader %s[] = {' % name)
        for n, v in cell['headers']:
            out.append('  {%s, %s},' % (json.dumps(n), json.dumps(v)))
        out.append('};')
        runtime = ', '.join('.%s = %s' % (k, str(v).lower() if type(v) is bool else v) for k, v in fields.items())
        language = cell.get('language_randomization')
        language_fields = ('%s, base::span(%s)' %
                           (json.dumps(language['base']), language['kind'].replace('-', '_'))
                           if language else 'nullptr, {}')
        entries.append('  {{%s}, %d, {base::span(%s)}, %s},' %
                       (runtime, PLATFORMS[cell['platform']], name, language_fields))
        catalog.append({'id': cell['id'], 'platform': cell['platform'],
                        'header_names': [name for name, _value in cell['headers']],
                        'priority': cell['priority'],
                        'h3_supported': cell['h3_supported'],
                        'h3_unavailable_reasons': cell['h3_unavailable_reasons'],
                        'evidence': cell['evidence']})
    out.append('inline constexpr FamilyProfile kFamilyProfiles[] = {')
    out.extend(entries)
    out.extend(['};', 'inline constexpr char kFamilyProfileCatalog[] = %s;' % json.dumps(canonical(catalog)),
                '}  // namespace minicronet', '#endif', ''])
    return '\n'.join(out)
