import {useEffect, useState} from 'react';

import {copyToClipboard} from '../../lib/clipboard';
import {t} from '../../lib/i18n';
import type {RemoteConfig} from '../../lib/types';
import {useStore} from '../../state/store';
import {Row, TextArea, TextField, Toggle} from './Fields';

const EMPTY: RemoteConfig = {
  enabled: false,
  hostname: '',
  team_domain: '',
  audience: '',
  owners: [],
  trusted: [],
};

const splitEmails = (text: string) =>
  text
    .split(/[\s,;]+/)
    .map(e => e.trim().toLowerCase())
    .filter(e => e.includes('@'));

/**
 * Remote access to this whole UI through Cloudflare Access (vice/remote.py).
 *
 * Saved on its own rather than through the page's draft: the switch takes
 * effect the moment it is flipped, and the people lists are what decide who
 * gets in, so neither should wait on an unrelated Save.
 */
export function RemoteAccess() {
  const {state, saveConfig, notify} = useStore();
  const saved = state.config?.remote ?? EMPTY;
  const live = state.status.remote_access;

  const [hostname, setHostname] = useState(saved.hostname);
  const [teamDomain, setTeamDomain] = useState(saved.team_domain);
  const [audience, setAudience] = useState(saved.audience);
  const [owners, setOwners] = useState(saved.owners.join('\n'));
  const [trusted, setTrusted] = useState(saved.trusted.join('\n'));
  const [busy, setBusy] = useState(false);

  // Seeded once the config arrives; later merges must not wipe typing.
  const [seeded, setSeeded] = useState(Boolean(state.config?.remote));
  useEffect(() => {
    if (seeded || !state.config?.remote) return;
    const r = state.config.remote;
    setHostname(r.hostname);
    setTeamDomain(r.team_domain);
    setAudience(r.audience);
    setOwners(r.owners.join('\n'));
    setTrusted(r.trusted.join('\n'));
    setSeeded(true);
  }, [seeded, state.config?.remote]);

  const save = async (patch: Partial<RemoteConfig>, done?: string) => {
    setBusy(true);
    try {
      await saveConfig({remote: patch});
      if (done) notify({kind: 'info', title: done, tone: 'accent', holdMs: 3000});
    } catch (err) {
      notify({
        kind: 'error',
        title: t('settings.errSave'),
        detail: (err as Error).message,
        tone: 'error',
        holdMs: 7000,
      });
    } finally {
      setBusy(false);
    }
  };

  const ownerList = splitEmails(owners);
  const dirty =
    hostname.trim() !== saved.hostname ||
    teamDomain.trim() !== saved.team_domain ||
    audience.trim() !== saved.audience ||
    ownerList.join(',') !== saved.owners.join(',') ||
    splitEmails(trusted).join(',') !== saved.trusted.join(',');

  const url = live?.url ?? (saved.hostname ? `https://${saved.hostname}` : null);
  const state_ = !saved.enabled
    ? t('settings.remoteOff')
    : live?.connected
      ? t('settings.remoteConnected')
      : live?.error
        ? t('settings.remoteProblem', {error: live.error})
        : t('settings.remoteConnecting');

  const copy = async () => {
    if (!url) return;
    if (await copyToClipboard(url)) {
      notify({kind: 'info', title: t('settings.remoteLinkCopied'), tone: 'accent', holdMs: 3000});
    }
  };

  return (
    <>
      <Row label={t('settings.remoteEnabled')} help={t('settings.remoteEnabledHelp')}>
        <Toggle
          label={t('settings.remoteEnabled')}
          checked={saved.enabled}
          disabled={busy || (!saved.enabled && !saved.owners.length)}
          onChange={enabled => void save({enabled})}
        />
      </Row>

      <Row
        label={t('settings.remoteLink')}
        help={state_}
        note={
          saved.enabled && live?.error ? {text: live.error, tone: 'warning'} : null
        }>
        <div className="remote-link">
          <code className="mono">{url ?? '-'}</code>
          <button type="button" className="btn btn-quiet" disabled={!url} onClick={() => void copy()}>
            {t('settings.remoteCopy')}
          </button>
          {url ? (
            <a className="btn btn-quiet" href={url} target="_blank" rel="noreferrer">
              {t('settings.remoteOpen')}
            </a>
          ) : null}
        </div>
      </Row>

      <Row label={t('settings.remoteOwners')} help={t('settings.remoteOwnersHelp')} stack>
        <TextArea
          label={t('settings.remoteOwners')}
          value={owners}
          rows={2}
          placeholder="you@example.com"
          onChange={setOwners}
        />
      </Row>

      <Row label={t('settings.remoteTrusted')} help={t('settings.remoteTrustedHelp')} stack>
        <TextArea
          label={t('settings.remoteTrusted')}
          value={trusted}
          rows={3}
          placeholder="friend@example.com"
          onChange={setTrusted}
        />
      </Row>

      <Row label={t('settings.remoteHostname')} help={t('settings.remoteHostnameHelp')}>
        <TextField
          label={t('settings.remoteHostname')}
          mono
          wide
          value={hostname}
          placeholder="vice.example.com"
          onChange={setHostname}
        />
      </Row>

      <Row label={t('settings.remoteTeam')} help={t('settings.remoteTeamHelp')}>
        <TextField
          label={t('settings.remoteTeam')}
          mono
          wide
          value={teamDomain}
          placeholder="team.cloudflareaccess.com"
          onChange={setTeamDomain}
        />
      </Row>

      <Row label={t('settings.remoteAudience')} help={t('settings.remoteAudienceHelp')}>
        <TextField
          label={t('settings.remoteAudience')}
          mono
          wide
          value={audience}
          onChange={setAudience}
        />
      </Row>

      <div className="remote-actions">
        <button
          type="button"
          className="btn"
          disabled={busy || !dirty || (saved.enabled && !ownerList.length)}
          onClick={() =>
            void save(
              {
                hostname: hostname.trim(),
                team_domain: teamDomain.trim(),
                audience: audience.trim(),
                owners: ownerList,
                trusted: splitEmails(trusted),
              },
              t('settings.saved'),
            )
          }>
          {t('settings.remoteSave')}
        </button>
      </div>
    </>
  );
}
