import type {Observation} from './sourceTypes';
import type {JsonSchema} from './apiSchema';
import type {CalendarEvent} from './calendarTypes';

export type Action = {method: string; params: Record<string, unknown>};
export type UserMessageReceipt={inputId:string;turnId:string;eventId?:string};
export type StepIntent={id:string;runId:string;eventId:string;kind:'message'|'decision';proposalId?:string;decision?:string};
export type Proposal = {id: string; version: number; status: string; summary: string; actionRequest?:string; recommendation: string; sourceNotificationId: string; decision?:string; decisionSource?:'manual'|'scenario'|'policy'; eventId?:string; updatedByEventId?:string; sourceInputId?:string; createdAt?:number; decidedAt?:number; resolvedAt?:number; sequence?:number; needsReview: boolean; notificationDismissed?:boolean; actions: Action[]; selectedOptionId?: string; options?: {id: string; label: string; actions: Action[]}[]; actionResults: {method?:string;params?:Record<string,unknown>;status?:string;error?:string;result?:unknown}[]};
export type Briefing = {key:string;version:number;domain:'work'|'life'|'travel'|'following'|'finance';title:string;conclusion:string;basis:string;next:string;updatedAt:number;validUntil:number;stale:boolean;followupId?:string;sources:{kind:'notification'|'calendar'|'proposal'|'email'|'observation';id:string}[]};
/** Runtime dynamic-script state (contract: planning/2026-11-17 §2). Present only for script tasks. */
export type ScriptAwait = {question:string;resolvedWhen:Record<string,string>[]};
export type ScriptEventMeta = {kind:string;source:Record<string,unknown>;mustKeep:boolean;notes:string;await:ScriptAwait|null;
  origin:'author'|'event_schedule_agent';reason:string|null;planId:string|null;changes:{planId:string;reason:string;before:Record<string,unknown>}[]};
export type ScriptPlanning = {id:string;status:'waiting_quiet'|'running'|'applied'|'failed';trigger:string;requestedAt?:number;startedAt?:number;finishedAt?:number;
  summary:string|null;rounds:number;failure:{code:'timeout'|'rounds'|'model'|'validation';message:string}|null;
  /** 'external': a host worker must claim the plan (script.plan.claim); claimedAt is set when it does. */
  executor?:'service'|'external';claimedAt?:number|null};
export type ScriptState = {
  version:number; events:Scenario['events']; meta:Record<string,ScriptEventMeta>;
  removed:{event:Scenario['events'][number];meta:ScriptEventMeta;planId:string;reason:string}[];
  awaitTimeoutMs:number;
  await:null|{eventId:string;question:string;resolvedWhen:Record<string,string>[];openedAt:number;openedSimAt:number;status:'open'|'resolved';baseline?:Record<string,unknown>;
    resolution:null|{by:'signal'|'timeout'|'skip';signal:Record<string,unknown>|null;at:number;simAt:number}};
  planning:ScriptPlanning|null;
  plans:FinishedPlan[];
  transition:null|SceneTransition; ownerWait?:null|OwnerWait;
  /** An operator's 执行下一个 still being carried out (planning, transition, short waits); absent in older runs. */
  step?:null|ManualStep;
  nextDynamicId:number; serverNow?:number;
};
/** Net before/after of one event a plan touched, in author format (`who`: display name); absent before 2026-11-19. */
export type PlanChange={op:'add'|'update'|'remove';id:string;kind:string;who:string|null;reason:string;
  before:Record<string,unknown>|null;after:Record<string,unknown>|null};
/** A finished plan; `changes` and `simAt` (phone time at the end) are absent in older runs. */
export type FinishedPlan=ScriptPlanning&{ops?:{op:string;id:string;reason:string}[];changes?:PlanChange[];simAt?:number};
/** A demo-clock scene change shown before the next event; script runs keep it in `script`, others in `clock`. */
export type SceneTransition={eventId:string|null;fromSimAt:number;toSimAt:number;startedAt:number;
  /** `source`: an Agent follow-up, NPC reply or service notice due before the next scripted event. Absent in older runs. */
  kind?:'event'|'source'|'planning'|'review';durationMs?:number|null;
  /** kind 'review': the manual step's finished plan shown before the jump (剧情已调整 / 剧情无需调整 / 按原剧本继续). */
  planId?:string;planStatus?:'applied'|'failed';changeCount?:number};
/** A manual step (scenario.next) kept until its plan, transition and delivery finish; planId when it planned first. */
export type ManualStep={id:string;requestedAt:number;fromSimAt:number;planId:string|null};
/** A demo-clock scene change held until the owner decides pending proposals or a script NPC finishes replying. */
export type OwnerWait={kind:'event'|'source';eventId:string|null;fromSimAt:number;toSimAt:number;since:number;limitMs:number;
  proposalIds:string[];npc:boolean;proceeded:null|{by:string;at:number}};
export type PhoneState = {
  script?: ScriptState;
  phoneRoutes?:{number:string;transport:'npc'|'twilio-human';npcId?:string;name?:string}[];
  audioChannelVersion?:number;
  telephony?:{calls:{id:string;number:string;displayName?:string;type?:string;status:string;endReason?:string;error?:string;transport?:string;partial?:string;audioMode?:string;channelState?:string;media?:{id:string;speaker:'agent'|'npc';delivery:string;audio:{provider:string;dataUrl?:string;durationMs?:number;sha256?:string}}[];messages:{id:string;speaker:'agent'|'npc'|'human';text:string;source?:string;audioId?:string;delivery?:string;audio?:{provider:string;dataUrl?:string}}[]}[]};
  callTransport?:'twilio-human';
  rollback?:{id:string;seq:number;status:'queued'|'failed'|'completed';error?:string};
  briefings?: Briefing[];
  observations?: Observation[];
  runId: string; phase: string; time: number; createdAt?: number; index: number; auto: boolean; agentReady: boolean; debug: boolean; readOnly?: boolean;
  clock?: {mode:'realtime';wallAt:number}|{mode:'demo';transition?:SceneTransition|null;ownerWait?:OwnerWait|null;step?:ManualStep|null}; rollbackFrozen?:string;
  storageFormat?: 'json' | 'sqlite';
  uiCapabilities?: {messageBodyEdits?: number; interactionContext?: number};
  userInputMode?: 'direct'|'visual'; userPolicy?: 'manual'|'inactive'|'approve'|'reject';
  scenarioCompletedAt?:number; postTaskDeadlineAt?:number; scenarioResult?:{reward:number;debug:boolean;interactive:boolean}; manualChatSupported?: boolean; interactive?: boolean; manualMessageCount?: number;
  userMessageInteractions?: {id:string;eventId:string;content:string;status:'pending'|'sent'|'cancelled';createdAt:number;timestamp:number;sentAt?:number;turnId?:string;inputId?:string}[];
  os?: {locked?:boolean;notifications?:Record<string,boolean>};
  user: {name: string; wxid: string; avatar?:string}; account: {name: string; address: string}; contacts: {name: string; wxid: string; avatar?:string; alias?:string}[];
  chats: {id: string; messages: {id: string; senderId: string; content: string; timestamp: number; read?:boolean; type?:'text'|'image'|'time'|'system'|'file'}[]}[];
  emails: {id: string; folder: 'inbox'|'sent'; subject: string; fromName: string; from: string; to: string; read: boolean; body: string; timestamp: number}[];
  followups?: {id:string;dueAt:number;reason:string;status:string}[];
  scenarioRollback?: {reason?:string|null;points:{eventId:string;index:number}[]};
  rollbackSource?: {runId:string;eventId:string;contextMode:string};
  calendarEvents?: CalendarEvent[];
  phoneApps?: Record<string, Record<string, any>>;
  moments: {id: string; wxid: string; content: string; timestamp: number; likedBy: string[]; comments: {id: string; wxid: string; content: string; timestamp: number}[]}[];
  notifications: {id: string; title: string; body: string; kind: string; timestamp: number; appId: string; route?:string; callId?:string; dismissed?: boolean; read?:boolean; wxid?:string; chatId?:string; observationId?:string; sourceMessageId?:string; turnId?:string; eventId?:string; updatedByEventId?:string; sourceInputId?:string; proposalId?:string; attention?:boolean; amount?:number; currency?:string; selected?:boolean}[];
  proposals: Proposal[];
  turns: AgentTurn[];
  inbox: {id: string; eventId: string; kind: string; content: string; data?: unknown}[];
  receipts: {eventId: string; outcome: string; mode: string; dynamic?: boolean; timestamp?:number; type?:string}[];
};
export type Scenario = {version: number; id: string; title: string; events: {id: string; at: string; type: string; mode?: string; notify?: boolean; data: Record<string, unknown>}[]};
export type Trace = {type: string; operationId?:string; turnId: string; eventId?: string; name?: string; input?: unknown; arguments?: unknown; response?: {ok: boolean; data?: unknown; error?: string}; runtime?: {source: string; status: string; reason?: string}; completion?: {summary: string; finalResponse?: string; outcome: string}; realAt: number};
export type AgentTurn = {id:string;replyToTurnId?:string;interactionResponse?:{kind:'answer'|'clarification'|'waiting';text:string};eventId:string;inputId:string;notificationId?:string|null;status:string;inputIds?:string[];mergedTurnIds?:string[];mergedInto?:string;outcome?:string;summary?:string;finalResponse?:string;proposalIds?:string[];queuedAt?:number;startedAt?:number;finishedAt?:number;runtime?:Trace['runtime']};
export type Catalog = {title?:string;method: string; description: string; parameters: JsonSchema; fields?:JsonSchema; example?:Record<string,unknown>; group?:string; groupLabel?:string; docsUrl?:string; usage?:string; write?: boolean};
