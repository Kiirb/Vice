import {useCallback, useMemo, useState} from 'react';

import {useStore, useViewer} from '../state/store';
import {useClipActions} from '../state/clipActions';
import {useImageActions} from '../state/imageActions';
import {api} from '../lib/api';
import {t} from '../lib/i18n';
import {type Clip} from '../lib/types';
import {ClipCard} from '../components/ClipCard';
import {ImageCard} from '../components/ImageCard';
import {ContextMenu} from '../components/ContextMenu';
import {PlaylistModal, type PlaylistDraft} from '../components/PlaylistModal';
import {Modal} from '../components/Modal';
import {IconMore, IconWarning} from '../components/Icons';
import {inputGroupFix} from '../lib/inputGroup';

export function Clips() {
  const {state, dispatch, visibleClips, visibleImages, hotkey, notify, refreshClips, refreshPlaylists} =
    useStore();
  const {playlists, currentPlaylistId, searchQuery, recentNew, status, config} = state;
  const {canManage} = useViewer();

  const playlist = currentPlaylistId
    ? (playlists.find(p => p.id === currentPlaylistId) ?? null)
    : null;

  const {actions, overlays} = useClipActions(visibleClips);
  // A playlist holds both kinds. All Clips stays clips only, and the Images
  // section stays images only, so this is the one screen that shows a mix.
  const images = playlist ? visibleImages : [];
  const {actions: imageActions, overlays: imageOverlays} = useImageActions();
  const [editingPlaylist, setEditingPlaylist] = useState<'new' | 'edit' | null>(null);
  const [confirmPlaylistDelete, setConfirmPlaylistDelete] = useState(false);
  const [playlistMenu, setPlaylistMenu] = useState<{x: number; y: number} | null>(null);

  const [selectMode, setSelectMode] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [confirmDeleteMany, setConfirmDeleteMany] = useState(false);
  const [deleting, setDeleting] = useState(false);

  const toggleSelect = useCallback(
    (clip: Clip) =>
      setSelected(prev => {
        const next = new Set(prev);
        if (next.has(clip.slug)) next.delete(clip.slug);
        else next.add(clip.slug);
        return next;
      }),
    [],
  );

  const exitSelectMode = useCallback(() => {
    setSelectMode(false);
    setSelected(new Set());
  }, []);

  const selectAll = useCallback(
    () => setSelected(new Set(visibleClips.map(c => c.slug))),
    [visibleClips],
  );

  const deleteSelected = useCallback(async () => {
    setDeleting(true);
    setConfirmDeleteMany(false);
    const slugs = [...selected];
    let failed = 0;
    for (const slug of slugs) {
      try {
        await api.deleteClip(slug);
      } catch {
        failed++;
      }
    }
    await refreshClips();
    exitSelectMode();
    setDeleting(false);
    const deleted = slugs.length - failed;
    if (deleted > 0) {
      notify({
        kind: 'info',
        title: t('clips.manyClipsDeleted', {count: deleted}),
        tone: 'neutral',
        holdMs: 3500,
      });
    }
    if (failed > 0) {
      notify({kind: 'error', title: t('clips.errDeleteMany'), tone: 'error', holdMs: 7000});
    }
  }, [selected, exitSelectMode, notify, refreshClips]);

  const selectActions = useMemo(
    () => (selectMode ? {...actions, onSelect: toggleSelect, onContextMenu: undefined} : actions),
    [selectMode, actions, toggleSelect],
  );

  const fail = (title: string) => (err: Error) =>
    notify({kind: 'error', title, detail: err.message, tone: 'error', holdMs: 7000});

  const submitPlaylist = async (draft: PlaylistDraft) => {
    if (editingPlaylist === 'edit' && playlist) {
      const result = await api.updatePlaylist(playlist.id, draft);
      if (result.ok === false) throw new Error(result.error || t('clips.errUpdatePlaylist'));
      await refreshPlaylists();
      notify({kind: 'info', title: t('clips.playlistUpdated'), tone: 'accent', holdMs: 3000});
    } else {
      const result = await api.createPlaylist(draft);
      if (result.ok === false) throw new Error(result.error || t('clips.errCreatePlaylist'));
      await refreshPlaylists();
      dispatch({type: 'setView', view: 'clips', playlistId: result.playlist.id});
      notify({
        kind: 'info',
        title: t('clips.playlistCreated', {name: draft.name}),
        tone: 'accent',
        holdMs: 3500,
      });
    }
    setEditingPlaylist(null);
  };

  const title = playlist ? playlist.name : t('clips.allClips');
  const count = visibleClips.length;
  const query = searchQuery.trim();
  const subtitle = query
    ? t('clips.countMatches', {count, query})
    : t('clips.countClips', {count});
  const empty = count === 0 && images.length === 0;
  const isAuto = playlist?.kind === 'auto';

  return (
    <div className="clips">
      <MobileBrowse />
      <header className="clips-head">
        <div className="clips-title">
          <h1>
            {playlist?.emoji ? <span className="clips-emoji">{playlist.emoji}</span> : null}
            {title}
          </h1>
          <p>{subtitle}</p>
        </div>

        <div className="clips-tools">
          {playlist ? (
            <button
              type="button"
              className="btn btn-quiet btn-icon-only"
              title={t('clips.playlistOptions')}
              aria-label={t('clips.playlistOptions')}
              onClick={e => {
                const r = e.currentTarget.getBoundingClientRect();
                setPlaylistMenu({x: r.right - 200, y: r.bottom + 6});
              }}>
              <IconMore size={16} />
            </button>
          ) : null}
          {!selectMode ? (
            <button type="button" className="btn btn-quiet" onClick={() => setEditingPlaylist('new')}>
              {t('clips.newPlaylist')}
            </button>
          ) : null}
          {!selectMode && visibleClips.length > 0 ? (
            <button type="button" className="btn btn-quiet" onClick={() => setSelectMode(true)}>
              {t('clips.select')}
            </button>
          ) : null}
          {selectMode ? (
            <button type="button" className="btn btn-quiet" onClick={exitSelectMode}>
              {t('clips.selectDone')}
            </button>
          ) : null}
          {canManage && !selectMode ? (
            <button
              type="button"
              className="btn"
              onClick={() => void api.triggerClip().catch(fail(t('clips.errSaveClip')))}>
              {t('clips.saveClip')}
            </button>
          ) : null}
        </div>
      </header>

      {status.hotkeys_available === false ? (
        <div className="banner" data-tone="warning" role="status">
          <IconWarning size={17} className="banner-icon" />
          <div className="banner-text">
            <strong>{t('clips.hotkeysUnavailableTitle')}</strong>
            <span>{t('clips.hotkeysUnavailableBody', {hotkey, fix: inputGroupFix(status.platform)})}</span>
          </div>
        </div>
      ) : null}

      {empty ? (
        <p className="home-empty">
          {query
            ? t('clips.emptySearch', {query})
            : playlist
              ? t('clips.emptyPlaylist')
              : t('clips.emptyLibrary', {
                  hotkey,
                  duration: config?.recording?.clip_duration ?? 20,
                })}
        </p>
      ) : null}

      {selectMode && count > 0 ? (
        <div className="clips-select-bar">
          <span className="clips-select-count">
            {t('clips.selectedCount', {count: selected.size})}
          </span>
          <button
            type="button"
            className="btn btn-quiet"
            onClick={selected.size === count ? () => setSelected(new Set()) : selectAll}>
            {selected.size === count ? t('clips.deselectAll') : t('clips.selectAll')}
          </button>
          <button
            type="button"
            className="btn btn-danger-solid"
            disabled={selected.size === 0 || deleting}
            onClick={() => setConfirmDeleteMany(true)}>
            {t('clips.deleteSelected', {count: selected.size})}
          </button>
        </div>
      ) : null}

      {count > 0 ? (
        <div className="clip-grid">
          {visibleClips.map(clip => (
            <ClipCard
              key={clip.slug}
              clip={clip}
              draggable={!selectMode}
              isNew={recentNew.includes(clip.slug)}
              actions={selectActions}
              selected={selected.has(clip.slug)}
            />
          ))}
        </div>
      ) : null}

      {images.length > 0 ? (
        <>
          <h2 className="clips-section">{t('clips.imagesHeading', {count: images.length})}</h2>
          <div className="clip-grid">
            {images.map(image => (
              <ImageCard key={image.slug} image={image} draggable actions={imageActions} />
            ))}
          </div>
        </>
      ) : null}

      {playlistMenu && playlist ? (
        <ContextMenu
          at={playlistMenu}
          heading={playlist.name}
          emptyLabel={t('common.noActions')}
          onClose={() => setPlaylistMenu(null)}
          items={[
            {
              id: 'edit',
              label: t('clips.editPlaylist'),
              onSelect: () => setEditingPlaylist('edit'),
            },
            {
              id: 'delete',
              label: t('clips.deletePlaylist'),
              danger: true,
              onSelect: () => setConfirmPlaylistDelete(true),
            },
          ]}
        />
      ) : null}

      <PlaylistModal
        open={editingPlaylist !== null}
        editing={editingPlaylist === 'edit' ? playlist : null}
        onClose={() => setEditingPlaylist(null)}
        onSubmit={submitPlaylist}
      />

      <Modal
        open={confirmPlaylistDelete}
        title={t('clips.confirmDeleteTitle')}
        onClose={() => setConfirmPlaylistDelete(false)}
        footer={
          <>
            <button
              type="button"
              className="btn btn-quiet"
              onClick={() => setConfirmPlaylistDelete(false)}>
              {t('common.keepIt')}
            </button>
            <button
              type="button"
              className="btn btn-danger-solid"
              onClick={() => {
                setConfirmPlaylistDelete(false);
                if (!playlist) return;
                void api
                  .deletePlaylist(playlist.id)
                  .then(async () => {
                    await refreshPlaylists();
                    dispatch({type: 'setView', view: 'clips', playlistId: null});
                    notify({
                      kind: 'info',
                      title: t('clips.playlistDeleted'),
                      tone: 'neutral',
                      holdMs: 3000,
                    });
                  })
                  .catch(fail(t('clips.errDeletePlaylist')));
              }}>
              {t('common.delete')}
            </button>
          </>
        }>
        <p>
          {t('clips.confirmDeleteBody')}
          {isAuto ? t('clips.confirmDeleteAuto') : ''}
        </p>
      </Modal>

      <Modal
        open={confirmDeleteMany}
        title={t('clips.confirmDeleteManyTitle', {count: selected.size})}
        onClose={() => setConfirmDeleteMany(false)}
        footer={
          <>
            <button
              type="button"
              className="btn btn-quiet"
              onClick={() => setConfirmDeleteMany(false)}>
              {t('common.keepIt')}
            </button>
            <button
              type="button"
              className="btn btn-danger-solid"
              onClick={() => void deleteSelected()}>
              {t('common.delete')}
            </button>
          </>
        }>
        <p>{t('clips.confirmDeleteManyBody', {count: selected.size})}</p>
      </Modal>

      {overlays}
      {imageOverlays}
    </div>
  );
}

/**
 * Search and playlists for phones. On a phone the navigation is a bottom tab
 * bar, which has no room for either, so they sit at the top of the clip list
 * instead. Hidden by CSS on anything wider.
 */
function MobileBrowse() {
  const {state, dispatch} = useStore();
  const {searchQuery, playlists, currentPlaylistId} = state;
  return (
    <div className="mobile-browse">
      <input
        type="search"
        className="text-input mobile-search"
        value={searchQuery}
        placeholder={t('nav.search')}
        aria-label={t('nav.search')}
        onChange={e => dispatch({type: 'setSearch', query: e.target.value})}
      />
      {playlists.length ? (
        <div className="mobile-chips" role="list">
          <button
            type="button"
            role="listitem"
            className="mobile-chip"
            aria-current={!currentPlaylistId || undefined}
            onClick={() => dispatch({type: 'setView', view: 'clips', playlistId: null})}>
            {t('nav.allClips')}
          </button>
          {playlists.map(playlist => (
            <button
              key={playlist.id}
              type="button"
              role="listitem"
              className="mobile-chip"
              aria-current={currentPlaylistId === playlist.id || undefined}
              onClick={() => dispatch({type: 'setView', view: 'clips', playlistId: playlist.id})}>
              {playlist.emoji ? <span aria-hidden="true">{playlist.emoji} </span> : null}
              {playlist.name}
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}
