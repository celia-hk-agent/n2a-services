"""Human-facing metadata derived from the exact executable API contracts."""
from copy import deepcopy
from functools import lru_cache
from .api_catalog import LEGACY_METHODS, catalog
from .phone_catalog import APPS
from .api_labels import method_title

GROUPS = {'system': '系统', 'notifications': '通知中心', 'phone': '手机与工具目录', 'agent': 'Agent 建议',
          'context': '外部观察', 'feishu': '飞书消息', **APPS}
FIELDS = {
    'id': '记录 ID；先查询当前实验中的真实记录。', 'wxid': '微信联系人 ID；可从 wechat.contacts.list 查询。',
    'query': '搜索关键词；不填写时不按关键词过滤。', 'offset': '分页起始位置，从 0 开始。',
    'limit': '本次最多返回的记录数。', 'patch': '只填写需要修改的字段，其余数据保持不变。',
    'content': '正文内容。', 'body': '邮件正文。', 'title': '标题。', 'name': '名称。',
    'to': '收件人邮箱地址（一个）。', 'subject': '邮件主题。',
    'text': '文本内容。', 'summary': '展示给用户的建议摘要。', 'recommendation': '建议理由及下一步。',
    'actionRequest': '可选的单行动作请求，最多80个Unicode字符，不得为空或含控制符。中文宜控制在20字内，保留关键结果、否定与条件；完整参数仍在 actions。仅为模型概括，不是授权或语义核验凭证；update 省略时清除旧值。',
    'actions': '获批后依次执行的操作，每项包含 method 和 params。',
    'options': '用户可选的替代方案，每项有独立操作列表。',
    'expectedVersion': '当前建议版本；先读取建议，避免覆盖新的修改。',
    'reason': '修改或取消的理由。', 'notificationId': '当前输入关联的通知 ID。', 'inputId': '本轮输入 ID。',
    'startAt': '开始时间，ISO 8601 格式并包含时区。', 'endAt': '结束时间，须晚于开始时间并包含时区。', 'date': '日期，YYYY-MM-DD 格式。',
    'path': '虚拟手机 /sdcard 内的路径，不是服务器路径。', 'directory': '虚拟手机目录路径。',
    'destination': '虚拟手机中的目标路径。', 'url': '任务提供的网页快照 URL；不访问真实互联网。',
    'folder': '邮箱文件夹：inbox 收件箱或 sent 已发送。', 'momentId': '朋友圈记录 ID。',
    'expression': '算术表达式，如 (12 + 8) * 3；不执行代码。', 'appId': 'App 标识。',
    'prefix': 'API 名称前缀，例如 notes.notes。', 'method': '要执行的完整 API 名称。',
    'params': '该 method 的参数，必须符合对应 API 契约。',
    'hour': '小时，24 小时制。', 'minute': '分钟。', 'amount': '模拟金额；不会进行真实支付。',
    'reminderMinutesBefore': '提前提醒分钟数；null 表示不设置分钟数。',
    'timezone': 'IANA 时区名称，例如 Asia/Hong_Kong。',
}


METHOD_HELP = {
    'wechat.messages.send': 'Send a text message to an existing WeChat contact and append it to the simulated chat history.',
    'email.messages.reply': 'Reply to an existing email by its ID; save the reply in sent mail and link it to the original thread.',
    'email.messages.send': 'Compose a new email to one address from the owner’s account and save it in sent mail; it is not linked to any thread.',
    'wechat.moments.post': 'Publish a text post to the owner’s simulated WeChat Moments feed.',
    'wechat.moments.like': 'Set or clear the owner’s like on an existing Moments post.',
    'wechat.moments.comment': 'Add the owner’s text comment to an existing Moments post.',
    'calendar.events.create': 'Create a calendar event with its time range, location and reminder settings.',
    'calendar.events.update': 'Update selected fields of an existing calendar event; omitted fields are preserved.',
}

EN_FIELDS = {
    'id': 'Record ID from the matching list API in this run.', 'wxid': 'WeChat contact ID returned by wechat.contacts.list.',
    'query': 'Search text; omit to skip keyword filtering.', 'offset': 'Zero-based pagination offset.',
    'limit': 'Maximum records to return.', 'patch': 'Fields to change; omitted fields retain their current values.',
    'content': 'Content text.', 'body': 'Email body text.', 'title': 'Title.', 'name': 'Name.',
    'to': 'One recipient email address.', 'subject': 'Email subject.',
    'summary': 'Suggestion summary shown to the user.', 'recommendation': 'Recommendation and rationale shown to the user.',
    'actionRequest': 'Optional single-line action intent, at most 80 Unicode characters; no blank text or control characters. Preserve the key result, negation and conditions. Exact parameters remain in actions. Model-authored display metadata, not authorization or semantic verification. Omission on update clears the previous value.',
    'expectedVersion': 'Current proposal version; read the proposal first to avoid overwriting newer edits.',
    'actions': 'Operations executed in order after approval, each with method and params.',
    'options': 'Alternative choices with their own action lists.', 'reason': 'Reason for the change or cancellation.',
    'startAt': 'Start time in ISO 8601 with timezone.', 'endAt': 'End time after startAt, in ISO 8601 with timezone.', 'path': 'Virtual phone path under /sdcard; not a server path.',
    'url': 'URL of a task-provided page snapshot; does not access the live Internet.',
    'expression': 'Arithmetic expression, such as (12 + 8) * 3; does not execute code.',
    'amount': 'Simulated amount; does not make a real payment.', 'timezone': 'IANA timezone, such as Asia/Hong_Kong.',
}


def field_help(name, schema, language='zh'):
    if language == 'en':
        if schema.get('description'):
            return schema['description']
        if name in EN_FIELDS:
            return EN_FIELDS[name]
        if name.endswith('Ids') or name.endswith('Id'):
            return 'Related record ID(s) from the matching API in this run.'
        if schema.get('type') == 'boolean':
            return 'true enables or selects this setting; false disables or clears it.'
        if schema.get('enum'):
            return 'Choose one of the listed values.'
        if schema.get('type') in ('object', 'array'):
            return 'Structured value; see the nested field definitions.'
        return f'{name}: use the type and constraints listed here.'

    if schema.get('description'):
        return schema['description']
    if name in FIELDS:
        return FIELDS[name]
    if name.endswith('Ids'):
        return '记录 ID 列表；使用当前实验查询返回的 ID。'
    if name.endswith('Id'):
        return '关联记录 ID；先查询对应资源，使用真实 ID。'
    if schema.get('type') == 'boolean':
        return 'true 表示启用或选中，false 表示关闭或取消。'
    if schema.get('enum'):
        return '从列出的可选值中选择。'
    if schema.get('type') == 'object':
        return '结构化参数；展开查看各子字段。'
    if schema.get('type') == 'array':
        return '列表参数；每项须符合下方元素定义。'
    return f'{name} 字段；格式与范围见类型约束。'


def example_value(schema, name=''):
    if 'enum' in schema:
        return schema['enum'][0]
    if 'oneOf' in schema:
        return example_value(schema['oneOf'][0], name)
    kind = schema.get('type')
    if isinstance(kind, list):
        kind = next((value for value in kind if value != 'null'), 'null')
    if kind == 'object' or 'properties' in schema:
        props = schema.get('properties', {})
        selected = list(schema.get('required', []))
        # Supply useful optional list filters, and one field for update patches.
        if not selected and props:
            selected = list(props)[:max(1, schema.get('minProperties', 0))]
        return {key: example_value(props[key], key) for key in selected}
    if kind == 'array':
        return [example_value(schema.get('items', {}), name.removesuffix('s')) for _ in range(max(1, schema.get('minItems', 0)))]
    if kind == 'boolean':
        return True
    if kind in {'integer', 'number'}:
        default = {'limit': 20, 'offset': 0, 'hour': 9, 'minute': 30, 'amount': 10, 'expectedVersion': 1}.get(name, 1)
        return min(schema.get('maximum', 100000), max(default, schema.get('minimum', 0), schema.get('exclusiveMinimum', -1) + 1))
    if kind == 'null':
        return None
    if schema.get('format') == 'date-time':
        return '2026-10-28T10:00:00+08:00' if name == 'endAt' else '2026-10-28T09:00:00+08:00'
    if schema.get('format') == 'date':
        return '2026-10-28'
    values = {'wxid': 'wxid_zhangwei', 'content': '收到，谢谢。',
              'body': '资料已收到，谢谢。', 'title': '项目会议', 'name': '示例名称', 'summary': '建议回复已收到',
              'recommendation': '确认后发送回复。', 'actionRequest': '回复确认已收到', 'reason': '用户更新了安排。', 'expression': '(12 + 8) * 3',
              'path': '/sdcard/notes.txt', 'directory': '/sdcard', 'destination': '/sdcard/notes-copy.txt',
              'url': 'https://example.com/project', 'timezone': 'Asia/Hong_Kong', 'query': '项目',
              'prefix': 'notes.notes', 'number': '13800000000', 'phoneNumber': '13800000000'}
    value = values.get(name, 'record-id' if name == 'id' or name.endswith('Id') else '示例内容')
    return value[:schema.get('maxLength', len(value))]


def annotate(schema, name='', language='zh'):
    value = deepcopy(schema)
    value['description'] = field_help(name, schema, language)
    if 'properties' in value:
        value['properties'] = {key: annotate(spec, key, language) for key, spec in value['properties'].items()}
    if 'items' in value:
        value['items'] = annotate(value['items'], name + '[]', language)
    if 'oneOf' in value:
        value['oneOf'] = [annotate(choice, name, language) for choice in value['oneOf']]
    return value


@lru_cache(maxsize=1)
def reference_catalog():
    methods = catalog('direct', include_legacy=True)
    order = list(GROUPS)
    for method in methods:
        method['description'] = METHOD_HELP.get(method['method'], method['description'])
        group = method['method'].split('.')[0]
        method.update(title=method_title(method['method']), group=group, groupLabel=GROUPS.get(group, group),
                      example=example_value(method['parameters']),
                      fields=annotate(method['parameters']),
                      docsUrl='/infra.html?page=api&method=' + method['method'])
        method['usage'] = ('会改变当前实验的模拟手机数据；在 Debug 模式执行，模型写入仍遵循审批规则。'
                           if method['write'] else '读取当前实验数据；需要 ID 时先调用对应列表 API。')
        if method['method'] in LEGACY_METHODS:
            method.update(legacy=True, usage='历史兼容接口；新实验的 Agent 工具列表与 Debug 选项不提供此接口。普通回复通过 finalResponse 展示。')
    return sorted(methods, key=lambda method: (order.index(method['group']), method['method']))


def parameter_rows(schema, prefix=''):
    rows = []
    for name, spec in schema.get('properties', {}).items():
        path = prefix + name
        constraints = {key: value for key, value in spec.items() if key not in {'description', 'properties', 'items', 'oneOf', 'required', 'additionalProperties'}}
        rows.append((path, name in schema.get('required', []), constraints, spec['description']))
        rows.extend(parameter_rows(spec, path + '.'))
        if spec.get('items'):
            rows.extend(parameter_rows(spec['items'], path + '[].'))
    for index, variant in enumerate(schema.get('oneOf', [])):
        rows.extend(parameter_rows(variant, prefix + f'[variant {index + 1}].'))
    return rows
