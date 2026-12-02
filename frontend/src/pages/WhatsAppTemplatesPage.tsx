import React, { useCallback, useEffect, useState } from 'react';
import { AlertCircle, CheckCircle2, Cloud, Loader2, RefreshCw } from 'lucide-react';
import { Link } from 'react-router-dom';
import MetaTemplateManager from '../components/whatsapp/MetaTemplateManager/MetaTemplateManager.tsx';
import WhatsAppSectionNav from '../components/whatsapp/WhatsAppSectionNav/WhatsAppSectionNav.tsx';
import { useTheme } from '../contexts/ThemeContext.tsx';
import {
  getWhatsAppCloudConnection,
  type WhatsAppCloudConnection,
  type WhatsAppCloudStatus,
} from '../services/api.ts';
import styles from './WhatsAppTemplatesPage.module.css';

interface ConnectionStateCopy {
  title: string;
  description: string;
}

const CONNECTION_STATE_COPY: Record<WhatsAppCloudStatus, ConnectionStateCopy> = {
  not_configured: {
    title: 'Conecte a API Oficial da Meta',
    description: 'Os templates ficam disponíveis depois que um número oficial é conectado e validado.',
  },
  pending: {
    title: 'A conexão da Meta está pendente',
    description: 'Conclua o cadastro e valide o número oficial antes de gerenciar templates.',
  },
  active: {
    title: 'API Oficial conectada',
    description: 'A conexão está pronta para gerenciar templates.',
  },
  invalid: {
    title: 'A conexão da Meta precisa ser validada',
    description: 'Valide novamente o acesso ao número oficial para carregar e criar templates.',
  },
  error: {
    title: 'A conexão da Meta precisa de atenção',
    description: 'Revise a configuração da API Oficial antes de gerenciar templates.',
  },
  disconnected: {
    title: 'A API Oficial está desconectada',
    description: 'Reconecte o número oficial para voltar a carregar e criar templates.',
  },
};

const getConnectionErrorMessage = (error: unknown): string => {
  const candidate = error as {
    response?: { status?: number; data?: { detail?: unknown } };
    message?: unknown;
  };

  if (candidate?.response?.status === 403) {
    return 'Seu acesso não permite gerenciar a conexão e os templates da Meta nesta empresa.';
  }

  const detail = candidate?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (typeof candidate?.message === 'string' && candidate.message.trim()) return candidate.message;
  return 'Não foi possível verificar a conexão da Meta.';
};

const WhatsAppTemplatesPage: React.FC = () => {
  const { isDark } = useTheme();
  const [connection, setConnection] = useState<WhatsAppCloudConnection | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const loadConnection = useCallback(async () => {
    setIsLoading(true);
    setLoadError(null);

    try {
      setConnection(await getWhatsAppCloudConnection());
    } catch (error) {
      setConnection(null);
      setLoadError(getConnectionErrorMessage(error));
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadConnection();
  }, [loadConnection]);

  const isMetaReady = Boolean(connection?.configured && connection.status === 'active');
  const connectionCopy = CONNECTION_STATE_COPY[connection?.status || 'not_configured'];
  const connectionLabel = connection?.verified_name || connection?.display_phone_number || 'API Oficial da Meta';

  return (
    <div className={styles.page} data-dark={isDark ? 'true' : 'false'}>
      <div className={styles.content}>
        <div className={styles.contextRow}>
          <WhatsAppSectionNav />
          {isMetaReady && (
            <span className={styles.connectionBadge} title={connectionLabel}>
              <CheckCircle2 aria-hidden="true" />
              <span>{connectionLabel}</span>
            </span>
          )}
        </div>

        {isLoading && (
          <section className={styles.statePanel} role="status" aria-live="polite">
            <div className={styles.stateIcon}>
              <Loader2 className={styles.spinning} aria-hidden="true" />
            </div>
            <div>
              <h1>Verificando a API Oficial</h1>
              <p>Confirmando a conexão desta empresa antes de carregar os templates.</p>
            </div>
          </section>
        )}

        {!isLoading && loadError && (
          <section className={styles.statePanel} role="alert">
            <div className={`${styles.stateIcon} ${styles.stateIconDanger}`}>
              <AlertCircle aria-hidden="true" />
            </div>
            <div className={styles.stateBody}>
              <h1>Não foi possível abrir os templates</h1>
              <p>{loadError}</p>
              <button type="button" className={styles.secondaryButton} onClick={() => void loadConnection()}>
                <RefreshCw aria-hidden="true" />
                Tentar novamente
              </button>
            </div>
          </section>
        )}

        {!isLoading && !loadError && !isMetaReady && (
          <section className={styles.statePanel}>
            <div className={styles.stateIcon}>
              <Cloud aria-hidden="true" />
            </div>
            <div className={styles.stateBody}>
              <h1>{connectionCopy.title}</h1>
              <p>{connectionCopy.description}</p>
              <Link className={styles.primaryButton} to="/whatsapp">
                Ir para conexões
              </Link>
            </div>
          </section>
        )}

        {!isLoading && !loadError && isMetaReady && <MetaTemplateManager />}
      </div>
    </div>
  );
};

export default WhatsAppTemplatesPage;
