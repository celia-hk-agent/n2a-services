"""Chinese operation labels shared by the API reader and recorded tool rows."""
from .phone_catalog import APPS

RESOURCES = {
 'checkout':'结算资料','tables':'餐厅桌位','reservations':'订座','rides':'用车','sessions':'景区场次',
 'admissions':'门票订单','fares':'机票运价','loyalty':'会员权益','agreements':'扣款协议','movements':'资金划转',
 'receipts':'费用凭证','claims':'报销单',
 'people':'联系人','calls':'通话','audio':'语音','conversations':'会话','messages':'消息',
 'notes':'笔记','folders':'文件夹','todos':'待办','alarms':'闹钟','cities':'城市','worldClocks':'世界时钟',
 'tabs':'标签页','history':'历史记录','pages':'网页','files':'文件','media':'媒体','albums':'相册',
 'reading':'方向读数','device':'设备信息','preferences':'偏好设置','wifi':'无线网络','themes':'主题',
 'current':'当前主题','savedCities':'关注城市','forecasts':'天气预报','places':'地点','routes':'路线',
 'savedPlaces':'收藏地点','location':'当前位置','tracks':'歌曲','playlists':'歌单','library':'音乐收藏',
 'player':'播放器','queue':'播放队列','artists':'音乐人','books':'书籍','users':'用户','shelf':'书架',
 'progress':'阅读进度','records':'阅读记录','videos':'视频','authors':'作者','comments':'评论',
 'notifications':'通知','posts':'帖子','communities':'社区','meetings':'会议','contacts':'联系人',
 'active':'当前会议','trains':'车次','passengers':'乘车人','orders':'订单','invoices':'发票',
 'balance':'余额','transactions':'交易记录','bankCards':'银行卡','products':'商品','saved':'收藏',
 'cart':'购物车','settings':'设置','profile':'个人资料','transfers':'转账','refunds':'退款',
 'flights.disruptions':'航班异常','flights.change_options':'航班改签选项','flights.changes':'航班改签',
 'hotels':'酒店','waivers':'费用豁免','cancellations':'取消费用','bookings':'预订','payments':'付款',
 'chats':'会话','events':'日程','moments':'朋友圈','apps':'应用','tools':'工具目录',
 'proposals':'建议','followups':'后续跟进','updates':'进展通知','briefings':'简报','observations':'外部观察',
 'interaction':'交互请求',
}
VERBS = {
 'preview':'预览','place':'下单','estimate':'估价','change':'变更','invoice':'开票','draft':'拟定',
 'inspect':'检查','list':'列出','get':'查看','search':'搜索','create':'创建','update':'修改','delete':'删除',
 'send':'发送','reply':'回复','submit':'提交','cancel':'取消','read':'读取','write':'写入',
 'trash':'移入回收站：','restore':'恢复','clear':'清空','activate':'切换到','set':'设置',
 'move':'移动','copy':'复制','mkdir':'创建文件夹：','favorite':'设置收藏：','connect':'连接',
 'disconnect':'断开','apply':'应用','add':'添加','remove':'移除','like':'设置点赞：',
 'control':'控制','follow':'设置关注：','react':'设置互动：','save':'保存到','join':'加入',
 'leave':'离开','configure':'配置','book':'预订','request':'申请','review':'审核',
 'quote':'查询报价：','post':'发布','comment':'评论','markRead':'标为已读：','dismiss':'移除',
 'schedule':'安排','upsert':'更新','respond':'回应',
}
SPECIAL = {
 'system.info':'查看手机与模拟时间','calculator.calculate':'计算表达式','calculator2.calculate':'计算表达式',
 'contacts.calls.dial':'发起电话','contacts.calls.listen':'读取通话内容','contacts.calls.speak':'向通话对方说话',
 'contacts.calls.hangup':'挂断电话','contacts.calls.answer':'接听电话','contacts.calls.active':'查看当前通话',
 'contacts.audio.synthesize':'合成语音','contacts.audio.transcribe':'转写语音',
 'spotify.playlists.tracks':'修改歌单曲目',
}
OWNERS = {'agent':'助手','context':'上下文','calendar':'日历','email':'邮箱','wechat':'微信',
          'phone':'手机','notifications':'通知中心', **APPS}


def method_title(method):
    if method in SPECIAL:
        return SPECIAL[method]
    parts = method.split('.')
    owner, verb = parts[0], parts[-1]
    resource = '.'.join(parts[1:-1])
    label = RESOURCES[resource] if resource else ''
    return f'{OWNERS[owner]} · {VERBS[verb]}{label}'
