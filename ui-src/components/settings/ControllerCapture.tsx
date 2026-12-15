import {useState} from 'react';

import {api} from '../../lib/api';
import {buttonComboLabel} from '../../lib/format';
import {t} from '../../lib/i18n';

/**
 * Click, then press a button or hold a combo on a controller and let go. The
 * daemon reads the controller (the page may not have focus while you hold it),
 * so this waits on the server rather than the browser's Gamepad API.
 */
export function ControllerCapture({
  value,
  onCapture,
  onTimeout,
}: {
  value: string;
  onCapture: (combo: string) => void;
  onTimeout: () => void;
}) {
  const [listening, setListening] = useState(false);

  const listen = async () => {
    if (listening) return;
    setListening(true);
    try {
      const {combo} = await api.captureController();
      if (combo) onCapture(combo);
      else onTimeout();
    } catch {
      onTimeout();
    } finally {
      setListening(false);
    }
  };

  return (
    <button
      type="button"
      className="key-capture mono"
      data-listening={listening || undefined}
      onClick={() => void listen()}>
      {listening
        ? t('controllerCapture.pressButtons')
        : value
          ? buttonComboLabel(value)
          : t('controllerCapture.setButtons')}
    </button>
  );
}
