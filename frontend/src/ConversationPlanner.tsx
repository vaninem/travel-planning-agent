import { useEffect, useRef, useState } from 'react';
import { Check, MessageCircle, Plus, Send, Sparkles } from 'lucide-react';
import {
  ApiError, answerConversation, createConversation, dateLabel, getConversation, planConversation, transportLabels,
} from './api';
import type { ConfigStatus, Conversation, ConversationAnswer, Job } from './api';

const storageKey = 'travel:conversation';
const priorities = {balanced: '综合均衡', value: '性价比', comfort: '住得舒适', location: '位置方便'};

function savedConversation() {
  try {return localStorage.getItem(storageKey);} catch {return null;}
}

function remember(id: string) {
  try {localStorage.setItem(storageKey, id);} catch { /* The server retains the conversation. */ }
}

export function ConversationPlanner({configStatus, onPlanned, onNew, onRefreshConfig}: {
  configStatus: ConfigStatus;
  onPlanned: (job: Job) => void;
  onNew: () => void;
  onRefreshConfig: () => void;
}) {
  const [conversation, setConversation] = useState<Conversation | null>(null);
  const [text, setText] = useState('');
  const [choices, setChoices] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const pending = useRef<{signature: string; answer: ConversationAnswer} | null>(null);
  const inFlight = useRef(false);
  const messages = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let stopped = false;
    async function load() {
      setLoading(true);
      setError(null);
      try {
        const saved = savedConversation();
        let next: Conversation;
        try {next = saved ? await getConversation(saved) : await createConversation();}
        catch (failure) {
          if (!(failure instanceof ApiError) || failure.status !== 404) throw failure;
          next = await createConversation();
        }
        if (!stopped) {setConversation(next); remember(next.id);}
      } catch (failure) {
        if (!stopped) setError(failure instanceof Error ? failure.message : '加载对话失败。');
      } finally {
        if (!stopped) setLoading(false);
      }
    }
    void load();
    return () => {stopped = true;};
  }, [reload]);

  useEffect(() => {
    messages.current?.scrollTo({top: messages.current.scrollHeight, behavior: 'smooth'});
  }, [conversation?.messages.length, busy]);

  async function send(selected = choices) {
    if (!conversation || inFlight.current || (!text.trim() && !selected.length)) return;
    inFlight.current = true;
    setBusy(true);
    setError(null);
    const input = {revision: conversation.revision, message: text.trim(),
      question_id: conversation.question?.id ?? null, choices: selected};
    const signature = JSON.stringify(input);
    const answer = pending.current?.signature === signature ? pending.current.answer :
      {...input, message_id: crypto.randomUUID()};
    pending.current = {signature, answer};
    try {
      const next = await answerConversation(conversation.id, answer);
      setConversation(next);
      setText('');
      setChoices([]);
      pending.current = null;
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409) {
        pending.current = null;
        setConversation(await getConversation(conversation.id).catch(() => conversation));
        setChoices([]);
      }
      setError(failure instanceof Error ? failure.message : '发送失败，请重试。');
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  async function startPlan() {
    if (!conversation || inFlight.current || configStatus !== 'ready') return;
    inFlight.current = true;
    setBusy(true);
    setError(null);
    try {
      const job = await planConversation(conversation.id, conversation.revision);
      setConversation({...conversation, job_id: job.id});
      onPlanned(job);
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409) setReload(value => value + 1);
      setError(failure instanceof Error ? failure.message : '提交失败，请重试。');
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  async function newConversation() {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError(null);
    try {
      const next = await createConversation();
      setConversation(next);
      remember(next.id);
      setText('');
      setChoices([]);
      pending.current = null;
      onNew();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : '创建对话失败。');
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  const draft = conversation?.draft;
  const preferences = draft?.hotel_preferences;
  const hotelRequirements = [
    preferences?.area, preferences?.brand,
    preferences?.min_stars ? `${preferences.min_stars} 星及以上` : '',
    preferences?.bed_type === 'twin' ? '双床房' : preferences?.bed_type === 'double' ? '大床房' : '',
    preferences?.breakfast ? '含早餐' : '', preferences?.parking ? '有停车场' : '',
  ].filter(Boolean);

  return <section className="panel conversation-panel" aria-labelledby="conversation-title">
    <div className="conversation-heading">
      <h2 id="conversation-title"><MessageCircle size={18}/> 和旅序聊聊</h2>
      <button type="button" className="text-button" disabled={busy || loading} onClick={() => void newConversation()}>
        <Plus size={14}/> 新对话
      </button>
    </div>
    {loading && <p className="conversation-loading" role="status">正在读取对话…</p>}
    <div className="conversation-messages" role="log" aria-label="旅行需求对话" aria-live="polite" ref={messages}>
      {conversation?.messages.map((message, index) => <div className={`chat-message chat-${message.role}`} key={index}>
        <span className="chat-speaker">{message.role === 'user' ? '你' : '旅序'}</span>
        <p>{message.content}</p>
      </div>)}
      {busy && <p className="chat-thinking" role="status">正在整理你的要求…</p>}
    </div>
    {!!conversation?.question?.choices.length && <fieldset className="conversation-options" disabled={busy}>
      <legend>{conversation.question.multiple ? '可多选，也可以直接输入回答' : '选择回答，或在下方直接输入'}</legend>
      {conversation.question.choices.map(option => <button type="button" className={choices.includes(option.id) ? 'chat-choice chosen' : 'chat-choice'}
        aria-pressed={conversation.question?.multiple ? choices.includes(option.id) : undefined}
        key={option.id} onClick={() => {
          if (!conversation.question?.multiple) {void send([option.id]); return;}
          setChoices(existing => {
            if (option.id === 'none') return existing.includes('none') ? [] : ['none'];
            const filtered = existing.filter(item => item !== 'none' &&
              !(option.id === 'double' && item === 'twin') && !(option.id === 'twin' && item === 'double'));
            return filtered.includes(option.id) ? filtered.filter(item => item !== option.id) : [...filtered, option.id];
          });
        }}>{choices.includes(option.id) && <Check size={12}/>} {option.label}</button>)}
    </fieldset>}
    {conversation?.ready && draft && <section className="conversation-summary" aria-label="确认旅行需求">
      <h3>确认这趟旅行</h3>
      <p><strong>{draft.city}</strong> · {draft.start_date && dateLabel(draft.start_date)}起 · {draft.days} 天 · {draft.travelers} 人</p>
      <p>全团预算 {draft.budget == null ? '暂不设上限' : `¥${draft.budget.toLocaleString()}`}
        {draft.transport && ` · ${transportLabels[draft.transport]}`}</p>
      {!!draft.interests?.length && <p>{draft.interests.join(' · ')}</p>}
      {draft.hotel ? <>
        <p>酒店 · {priorities[preferences?.priority ?? 'balanced']}
          {preferences?.nightly_max != null ? ` · 每间每晚 ≤ ¥${preferences.nightly_max}` : ' · 按总预算安排'}</p>
        {!!hotelRequirements.length && <p>{hotelRequirements.join(' · ')}</p>}
      </> : <p>已安排住宿</p>}
      <button type="button" className="primary-button" disabled={busy || configStatus !== 'ready'} onClick={() => void startPlan()}>
        <Sparkles size={15}/>{conversation.job_id ? '查看这份行程' : '确认并开始规划'}
      </button>
    </section>}
    <form className="chat-composer" onSubmit={event => {event.preventDefault(); void send();}}>
      <label htmlFor="chat-input" className="sr-only">输入旅行要求或回答</label>
      {conversation?.question?.id === 'start_date' && <input className="chat-date" aria-label="选择出发日期" type="date"
        value={/^\d{4}-\d{2}-\d{2}$/.test(text) ? text : ''} onChange={event => setText(event.target.value)} disabled={busy}/>}
      <textarea id="chat-input" value={text} maxLength={2000} rows={3} disabled={busy || loading || !conversation}
        placeholder={conversation?.ready ? '继续调整，例如酒店换成双床房，每晚不超过 600 元' : '例如，想去杭州玩三天，两个人，想逛西湖、吃点当地美食'}
        onChange={event => setText(event.target.value)}
        onKeyDown={event => {
          if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
            event.preventDefault(); void send();
          }
        }}/>
      <div className="composer-actions">
        <span>Enter 发送 · Shift + Enter 换行</span>
        <button type="submit" className="primary-button" disabled={busy || loading || !conversation || (!text.trim() && !choices.length)}>
          <Send size={14}/>{choices.length ? '确认选择' : '发送'}
        </button>
      </div>
    </form>
    {error && <div className="form-error" role="alert">{error}
      {!conversation && <button className="text-button" onClick={() => setReload(value => value + 1)}>重新连接</button>}
    </div>}
    {configStatus !== 'ready' && <p className="field-help chat-service-status">
      {configStatus === 'checking' ? '正在检查规划服务。' : '可以先整理需求，开始规划前需要连接实时服务。'}
      <button className="text-button" onClick={onRefreshConfig}>重新检查</button>
    </p>}
  </section>;
}
