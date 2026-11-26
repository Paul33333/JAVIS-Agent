/**
 * 账户与用量 — the sidebar account menu's destination: the user's token usage,
 * their account, and (admins) per-member usage and, in invite mode, invites.
 */
import { useSearchParams } from 'react-router-dom';
import { useChatStore } from '../store/chatStore';
import PageHeader, { Page, Tabs } from '../components/shell/PageHeader';
import AdminPanel from '../components/account/AdminPanel';
import ProfilePanel from '../components/account/ProfilePanel';
import UsagePanel from '../components/account/UsagePanel';

export default function AccountPage() {
  const isAdmin = useChatStore(s => !!s.currentUser?.is_admin);
  const [params, setParams] = useSearchParams();
  const tabs: [string, string][] = [['usage', '用量'], ['account', '账户'], ...(isAdmin ? [['admin', '成员'] as [string, string]] : [])];
  const requested = params.get('tab') ?? '';
  const tab = tabs.some(([id]) => id === requested) ? requested : 'usage';

  return (
    <Page>
      <PageHeader title="账户与用量">
        <Tabs tabs={tabs} value={tab} onChange={t => setParams(t === 'usage' ? {} : { tab: t }, { replace: true })} />
      </PageHeader>
      {/* The tabs' hairline opens the first section. */}
      <div className="[&>*>section:first-child]:border-t-0 [&>*>section:first-child]:pt-0">
        {tab === 'usage' && <UsagePanel />}
        {tab === 'account' && <ProfilePanel />}
        {tab === 'admin' && <AdminPanel />}
      </div>
    </Page>
  );
}
