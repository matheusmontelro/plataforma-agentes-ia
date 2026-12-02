import React, { useEffect, useState, useRef } from 'react';
import { Link } from 'react-router-dom';
import api, {
  completeWhatsAppCloudSignup,
  disconnectWhatsAppCloud,
  getWhatsAppCloudBootstrap,
  getWhatsAppCloudConnection,
  getWahaSessionStatus,
  type WhatsAppCloudBootstrap,
  type WhatsAppCloudConnection,
  startWahaSession,
  connectWaha,
  validateWhatsAppCloudConnection,
} from '../services/api';
import { useTheme } from '../contexts/ThemeContext.tsx';
import {
  QrCode,
  RefreshCcw,
  Smartphone,
  AlertCircle,
  Power,
  RotateCcw,
  ArrowLeft,
  Activity,
  CheckCircle2,
  Clock3,
  ShieldCheck,
  Wifi,
  Loader2,
  Phone,
  BadgeCheck,
  Building2,
  Cloud,
  FileText,
} from 'lucide-react';
import ConfirmDeleteModal from '../components/ConfirmDeleteModal.tsx';
import WhatsAppSectionNav from '../components/whatsapp/WhatsAppSectionNav/WhatsAppSectionNav.tsx';
import {
  AgentiveAlert,
  agentiveIconButtonClass,
  agentiveInputClass,
  agentivePanelClass,
  agentivePrimaryButtonClass,
  agentiveSecondaryButtonClass,
} from '../components/AgentiveUI.tsx';

interface StatusData {
  connected: boolean;
  state: string;
  [key: string]: any;
}

interface DeviceData {
  id: string;
  name: string;
  phone: string;
  imgUrl: string;
  isBusiness: boolean;
  device: {
    sessionName: string;
    device_model: string;
  };
  [key: string]: any;
}

type Provider = 'zapi' | 'waha' | 'meta_cloud' | null;
type ConfigurableProvider = Exclude<Provider, null | 'zapi'>;
type CloudSignupMode = 'new_number' | 'coexistence';

interface MetaCloudProviderConfig {
  enabled?: boolean;
  phone_number_id?: string | null;
  waba_id?: string | null;
  display_phone_number?: string | null;
  verified_name?: string | null;
}

interface WahaProviderConfig {
  enabled?: boolean;
  session_name?: string | null;
}

interface WhatsAppProvidersConfigResponse {
  provider?: Provider;
  config?: Record<string, unknown> | null;
  providers?: {
    meta_cloud?: MetaCloudProviderConfig | null;
    waha?: WahaProviderConfig | null;
  } | null;
}

interface WhatsAppConfigSnapshot {
  provider: Provider;
  hasConfig: boolean;
  hasMetaCloudConfig: boolean;
  hasWahaConfig: boolean;
}

interface EmbeddedSignupSelection {
  businessId: string;
  wabaId: string;
  phoneNumberId: string;
  coexistence: boolean;
}

interface EmbeddedSignupResult {
  code: string;
  selection: EmbeddedSignupSelection;
}

type ClientStatusTone = 'success' | 'warning' | 'danger' | 'neutral';

interface ClientStatusCopy {
  label: string;
  helper: string;
  tone: ClientStatusTone;
}

const FACEBOOK_SDK_ID = 'facebook-jssdk';
const FACEBOOK_SDK_URL = 'https://connect.facebook.net/pt_BR/sdk.js';
const META_ASSET_ID_PATTERN = /^\d{5,32}$/;
const FACEBOOK_MESSAGE_ORIGINS = new Set([
  'https://www.facebook.com',
  'https://web.facebook.com',
  'https://business.facebook.com',
]);
let facebookSdkLoadPromise: Promise<void> | null = null;

export const isConfirmedEmbeddedSignupCoexistenceEvent = (
  eventName: unknown,
): boolean => eventName === 'FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING';

const loadFacebookSdk = async (appId: string, apiVersion: string): Promise<FacebookSdk> => {
  if (!facebookSdkLoadPromise) {
    facebookSdkLoadPromise = new Promise<void>((resolve, reject) => {
      if (window.FB) {
        resolve();
        return;
      }

      const existingScript = document.getElementById(FACEBOOK_SDK_ID) as HTMLScriptElement | null;
      const script = existingScript || document.createElement('script');
      const handleLoad = () => resolve();
      const handleError = () => reject(new Error('Não foi possível carregar o cadastro da Meta. Verifique bloqueadores de conteúdo e tente novamente.'));

      script.addEventListener('load', handleLoad, { once: true });
      script.addEventListener('error', handleError, { once: true });

      if (!existingScript) {
        script.id = FACEBOOK_SDK_ID;
        script.src = FACEBOOK_SDK_URL;
        script.async = true;
        script.defer = true;
        document.head.appendChild(script);
      }
    }).catch((sdkError) => {
      facebookSdkLoadPromise = null;
      throw sdkError;
    });
  }

  await facebookSdkLoadPromise;

  if (!window.FB) {
    throw new Error('O cadastro da Meta não ficou disponível. Atualize a página e tente novamente.');
  }

  window.FB.init({
    appId,
    cookie: true,
    version: apiVersion,
    xfbml: false,
  });

  return window.FB;
};

const startEmbeddedSignup = (
  facebookSdk: FacebookSdk,
  configurationId: string,
  signupMode: CloudSignupMode,
): Promise<EmbeddedSignupResult> => new Promise((resolve, reject) => {
  let authorizationCode = '';
  let selection: EmbeddedSignupSelection | null = null;
  let settled = false;

  const cleanup = () => {
    window.removeEventListener('message', handleEmbeddedSignupMessage);
    window.clearTimeout(timeoutId);
  };

  const finish = () => {
    if (settled || !authorizationCode || !selection) return;
    settled = true;
    cleanup();
    resolve({ code: authorizationCode, selection });
  };

  const fail = (signupError: Error) => {
    if (settled) return;
    settled = true;
    cleanup();
    reject(signupError);
  };

  function handleEmbeddedSignupMessage(event: MessageEvent) {
    if (!FACEBOOK_MESSAGE_ORIGINS.has(event.origin)) return;

    let payload: any;
    try {
      payload = typeof event.data === 'string' ? JSON.parse(event.data) : event.data;
    } catch {
      return;
    }

    if (!payload || payload.type !== 'WA_EMBEDDED_SIGNUP') return;

    if (payload.event === 'FINISH' || payload.event === 'FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING') {
      const data = payload.data || {};
      const businessId = String(data.business_id || '').trim();
      const wabaId = String(data.waba_id || '').trim();
      const phoneNumberId = String(data.phone_number_id || '').trim();

      if (
        !META_ASSET_ID_PATTERN.test(businessId)
        || !META_ASSET_ID_PATTERN.test(wabaId)
        || !META_ASSET_ID_PATTERN.test(phoneNumberId)
      ) {
        fail(new Error('A Meta não retornou todos os dados do número. Reabra o cadastro e tente novamente.'));
        return;
      }

      const coexistenceConfirmed = isConfirmedEmbeddedSignupCoexistenceEvent(
        payload.event,
      );
      if (signupMode === 'coexistence' && !coexistenceConfirmed) {
        fail(new Error(
          'A Meta não confirmou a coexistência com o WhatsApp Business. Reabra o cadastro e conclua essa opção no ambiente da Meta.',
        ));
        return;
      }

      selection = {
        businessId,
        wabaId,
        phoneNumberId,
        coexistence: coexistenceConfirmed,
      };
      finish();
      return;
    }

    if (payload.event === 'CANCEL') {
      fail(new Error('O cadastro da Meta foi cancelado antes da conclusão.'));
      return;
    }

    if (payload.event === 'ERROR') {
      fail(new Error('A Meta não conseguiu concluir o cadastro. Revise os dados no painel exibido e tente novamente.'));
    }
  }

  const timeoutId = window.setTimeout(() => {
    fail(new Error('O cadastro da Meta expirou. Abra o fluxo novamente para continuar.'));
  }, 5 * 60 * 1000);

  window.addEventListener('message', handleEmbeddedSignupMessage);

  try {
    facebookSdk.login((response) => {
      const code = String(response.authResponse?.code || '').trim();
      if (!code) {
        fail(new Error('A autorização da Meta não foi concluída. Tente novamente.'));
        return;
      }
      authorizationCode = code;
      finish();
    }, {
      config_id: configurationId,
      extras: {
        ...(signupMode === 'coexistence'
          ? { featureType: 'whatsapp_business_app_onboarding' as const }
          : {}),
        sessionInfoVersion: '3',
      },
      response_type: 'code',
      override_default_response_type: true,
    });
  } catch {
    fail(new Error('Não foi possível abrir o cadastro da Meta. Atualize a página e tente novamente.'));
  }
});

const getCloudApiErrorMessage = (error: any, fallback: string) => {
  const detail = error?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (error instanceof Error && error.message) return error.message;
  return fallback;
};

const describeMissingCloudConfiguration = (missingConfiguration: string[]) => {
  const labels = new Set<string>();

  missingConfiguration.forEach((item) => {
    const normalized = item.toUpperCase();
    if (normalized.includes('APP_ID')) labels.add('aplicativo Meta');
    else if (normalized.includes('CONFIG')) labels.add('configuração do cadastro oficial');
    else if (normalized.includes('VERSION')) labels.add('versão da API da Meta');
    else labels.add('configuração global da integração');
  });

  const missing = Array.from(labels);
  return missing.length > 0
    ? `A equipe Agentive ainda precisa configurar: ${missing.join(', ')}.`
    : 'A API Oficial ainda não foi configurada no ambiente da Agentive.';
};

const normalizeWhatsAppStatus = (rawStatus?: string | null) => {
  return String(rawStatus || '').trim().toUpperCase().replace(/[-\s]/g, '_');
};

const getWhatsAppStatusCopy = (
  connected: boolean,
  rawStatus?: string | null,
  hasProvider = false,
  isConfiguring = false,
): ClientStatusCopy => {
  const normalized = normalizeWhatsAppStatus(rawStatus);

  if (connected || normalized === 'WORKING' || normalized === 'READY') {
    return {
      label: 'Conectado',
      helper: 'Pronto para atender e automatizar conversas.',
      tone: 'success',
    };
  }

  if (normalized === 'SCAN_QR' || normalized === 'SCAN_QR_CODE' || normalized === 'QR_PENDENTE') {
    return {
      label: 'Aguardando leitura do QR',
      helper: 'Escaneie o QR Code no celular para concluir.',
      tone: 'warning',
    };
  }

  if (normalized === 'STARTING' || normalized === 'CONNECTING') {
    return {
      label: 'Conectando',
      helper: 'Estamos preparando a conexão com este WhatsApp.',
      tone: 'warning',
    };
  }

  if (normalized === 'FAILED') {
    return {
      label: 'Precisa reconectar',
      helper: 'Reconecte este WhatsApp para voltar a usar o canal.',
      tone: 'danger',
    };
  }

  if (normalized === 'STOPPED' || normalized === 'DISCONNECTED') {
    return {
      label: 'Desconectado',
      helper: 'Conecte este WhatsApp para liberar atendimento e automações.',
      tone: 'neutral',
    };
  }

  if (normalized === 'NOT_FOUND') {
    return {
      label: 'Não configurado',
      helper: 'Crie a conexão deste WhatsApp para começar.',
      tone: 'neutral',
    };
  }

  if (isConfiguring) {
    return {
      label: 'Configurando',
      helper: 'Estamos preparando uma conexão segura para este WhatsApp.',
      tone: 'warning',
    };
  }

  if (hasProvider) {
    return {
      label: 'Verificando conexão',
      helper: 'Consultando o status deste WhatsApp.',
      tone: 'warning',
    };
  }

  return {
    label: 'Sem configuração',
    helper: 'Conecte um WhatsApp para iniciar.',
    tone: 'neutral',
  };
};

const getCloudStatusCopy = (connection?: WhatsAppCloudConnection | null): ClientStatusCopy => {
  if (!connection?.configured || connection.status === 'not_configured') {
    return {
      label: 'Não configurado',
      helper: 'Cadastre um número pela API Oficial da Meta para começar.',
      tone: 'neutral',
    };
  }

  if (connection.status === 'active') {
    return {
      label: 'Conectado',
      helper: 'API Oficial validada para atendimento e automações.',
      tone: 'success',
    };
  }

  if (connection.status === 'pending') {
    return {
      label: 'Validando com a Meta',
      helper: 'O cadastro foi recebido e ainda está sendo validado.',
      tone: 'warning',
    };
  }

  if (connection.status === 'invalid') {
    return {
      label: 'Precisa validar',
      helper: connection.last_error || 'Valide novamente o acesso deste número na Meta.',
      tone: 'danger',
    };
  }

  if (connection.status === 'error') {
    return {
      label: 'Erro na conexão',
      helper: connection.last_error || 'A Meta não confirmou esta conexão.',
      tone: 'danger',
    };
  }

  return {
    label: 'Desconectado',
    helper: 'Conecte novamente a API Oficial para usar este número.',
    tone: 'neutral',
  };
};

const toClientWhatsAppMessage = (value?: string | null) => {
  return String(value || '')
    .replace(/\bwaha\b/gi, 'WhatsApp')
    .replace(/\bz-api\b/gi, 'WhatsApp')
    .replace(/\bsess[aã]o\s+WhatsApp\b/gi, 'conexão do WhatsApp')
    .replace(/\bprovider\b/gi, 'canal');
};

const isWhatsAppConnectedStatus = (status?: Partial<StatusData> | null) => {
  const normalized = normalizeWhatsAppStatus(status?.state || status?.status);
  return Boolean(status?.connected) || normalized === 'WORKING' || normalized === 'READY';
};

const WhatsAppConnectPage: React.FC = () => {
  const { isDark } = useTheme();

  // Legacy WhatsApp states
  const [instanceId, setInstanceId] = useState('');
  const [instanceToken, setInstanceToken] = useState('');
  const [hasConfig, setHasConfig] = useState(false);

  // WhatsApp QR states
  const [hasWahaConfig, setHasWahaConfig] = useState(false);
  const [wahaSessionName, setWahaSessionName] = useState('');

  // Meta WhatsApp Cloud API states
  const [cloudBootstrap, setCloudBootstrap] = useState<WhatsAppCloudBootstrap | null>(null);
  const [cloudConnection, setCloudConnection] = useState<WhatsAppCloudConnection | null>(null);
  const [hasMetaCloudConfig, setHasMetaCloudConfig] = useState(false);
  const [cloudProfilePictureFailed, setCloudProfilePictureFailed] = useState(false);
  const [isCloudBootstrapLoading, setIsCloudBootstrapLoading] = useState(false);
  const [cloudSignupMode, setCloudSignupMode] = useState<CloudSignupMode>('new_number');

  // Connection management
  const [currentProvider, setCurrentProvider] = useState<Provider>(null);
  const [selectedProvider, setSelectedProvider] = useState<Provider>(null);

  // Common states
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [deviceData, setDeviceData] = useState<DeviceData | null>(null);
  const [statusData, setStatusData] = useState<StatusData | null>(null);
  const [qrcodeBase64, setQrcodeBase64] = useState<string>('');
  const [isLoading, setIsLoading] = useState(false);
  const [qrAttempts, setQrAttempts] = useState(0);
  const qrIntervalRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const statusCheckIntervalRef = useRef<ReturnType<typeof setInterval> | null>(null);

  // Refs para manter valores atualizados nos intervals (evitar stale closure)
  const currentProviderRef = useRef<Provider>(currentProvider);
  const statusDataRef = useRef<StatusData | null>(statusData);

  // Modals
  const [showDisconnectModal, setShowDisconnectModal] = useState(false);
  const [showResetModal, setShowResetModal] = useState(false);
  const [disconnectProvider, setDisconnectProvider] = useState<ConfigurableProvider | null>(null);

  const clearStates = () => {
    setError('');
    setMessage('');
    setDeviceData(null);
    setStatusData(null);
    statusDataRef.current = null;
    setQrcodeBase64('');
    setQrAttempts(0);
  };

  const getWahaRequestParams = () => ({
    provider: 'waha',
    ...(wahaSessionName ? { external_account_id: wahaSessionName } : {}),
  });

  // Sincronizar refs com states (effect)
  useEffect(() => {
    currentProviderRef.current = currentProvider;
    console.log('🔄 Canal atual atualizado:', currentProvider);
  }, [currentProvider]);

  useEffect(() => {
    statusDataRef.current = statusData;
    console.log('🔄 statusDataRef atualizado:', statusData?.connected);
  }, [statusData]);

  // ==========================================
  // UNIFIED CONFIG DETECTION
  // ==========================================

  function applyCloudConnection(connection: WhatsAppCloudConnection | null) {
    setCloudProfilePictureFailed(false);
    setCloudConnection(connection);
  }

  async function fetchCloudConnectionStatus(silent = false): Promise<WhatsAppCloudConnection | null> {
    try {
      const connection = await getWhatsAppCloudConnection();
      applyCloudConnection(connection);
      return connection;
    } catch (cloudError: any) {
      if (!silent) {
        setError(getCloudApiErrorMessage(
          cloudError,
          'Não foi possível consultar a API Oficial da Meta.',
        ));
      }
      return null;
    }
  }

  async function fetchWhatsAppConfig(): Promise<WhatsAppConfigSnapshot> {
    try {
      const resp = await api.get<WhatsAppProvidersConfigResponse>('/webhook/whatsapp/config');
      const payload = resp.data || {};
      const legacyProvider = payload.provider || null;
      const legacyConfig = payload.config || null;

      // O contrato novo expõe cada provider de forma independente. Os campos
      // provider/config continuam como fallback para backends ainda não migrados.
      const metaConfig = payload.providers?.meta_cloud
        ?? (legacyProvider === 'meta_cloud' ? legacyConfig as MetaCloudProviderConfig : null);
      const wahaConfig = payload.providers?.waha
        ?? (legacyProvider === 'waha' ? legacyConfig as WahaProviderConfig : null);
      const zapiConfig = legacyProvider === 'zapi'
        ? legacyConfig as Record<string, unknown> | null
        : null;

      const sessionName = String(wahaConfig?.session_name || '').trim();
      const hasMetaProviderConfig = Boolean(metaConfig && metaConfig.enabled !== false);
      const hasWahaProviderConfig = Boolean(
        wahaConfig
        && wahaConfig.enabled !== false
        && sessionName,
      );
      const hasLegacyConfig = Boolean(zapiConfig);

      setHasWahaConfig(hasWahaProviderConfig);
      setWahaSessionName(hasWahaProviderConfig ? sessionName : '');
      setHasMetaCloudConfig(hasMetaProviderConfig);

      if (hasLegacyConfig) {
        setInstanceId(String(zapiConfig?.instance_id || ''));
        setInstanceToken(String(zapiConfig?.instance_token || ''));
        setHasConfig(true);
      } else {
        setHasConfig(false);
      }

      const provider = legacyProvider
        || (hasMetaProviderConfig ? 'meta_cloud' : hasWahaProviderConfig ? 'waha' : null);

      console.log('📡 Canais detectados:', {
        primary: provider,
        metaCloud: hasMetaProviderConfig,
        waha: hasWahaProviderConfig,
      });

      return {
        provider,
        hasConfig: hasMetaProviderConfig || hasWahaProviderConfig || hasLegacyConfig,
        hasMetaCloudConfig: hasMetaProviderConfig,
        hasWahaConfig: hasWahaProviderConfig,
      };
    } catch (err) {
      console.error('❌ Erro ao buscar config:', err);
      return {
        provider: null,
        hasConfig: false,
        hasMetaCloudConfig: false,
        hasWahaConfig: false,
      };
    }
  }

  // ==========================================
  // Legacy WhatsApp functions
  // ==========================================

  async function fetchZapiConfig(): Promise<boolean> {
    // Mantido para compatibilidade, mas não usado mais
    const result = await fetchWhatsAppConfig();
    return result.provider === 'zapi' && result.hasConfig;
  }

  async function fetchZapiStatus() {
    try {
      const resp = await api.get('/webhook/whatsapp/status');
      statusDataRef.current = resp.data;
      setStatusData(resp.data);
      return resp.data as StatusData;
    } catch (err) {
      console.error('Erro ao verificar status do WhatsApp legado:', err);
      setError('Não foi possível verificar o status deste WhatsApp.');
      return null;
    }
  }

  async function fetchZapiDevice() {
    try {
      const resp = await api.get('/webhook/whatsapp/device');
      setDeviceData(resp.data);
    } catch (err) {
      console.error('Erro ao obter dados do WhatsApp legado:', err);
    }
  }

  async function fetchZapiQRCode() {
    if (isWhatsAppConnectedStatus(statusData) || qrAttempts >= 3) return;

    try {
      const resp = await api.get('/webhook/whatsapp/qrcode');
      let qrcode = resp.data.qrcode;

      // Garantir que o QR code tenha o prefixo correto para exibição
      if (qrcode && !qrcode.startsWith('data:')) {
        qrcode = `data:image/png;base64,${qrcode}`;
      }

      setQrcodeBase64(qrcode);
      setQrAttempts((prev) => prev + 1);
    } catch (err) {
      console.error('Erro ao obter QR Code do WhatsApp legado:', err);
      setError('Não foi possível gerar o QRCode para conexão.');
    }
  }


  // ==========================================
  // WhatsApp QR functions
  // ==========================================

  async function fetchWahaStatus(silent = false) {
    try {
      const resp = await api.get('/webhook/whatsapp/status', {
        params: getWahaRequestParams(),
      });
      const statusData: StatusData = {
        connected: resp.data.connected,
        state: resp.data.state || resp.data.status
      };
      statusDataRef.current = statusData;
      setStatusData(statusData);
      return statusData;
    } catch (err) {
      console.error('Erro ao verificar status do WhatsApp:', err);
      if (!silent) {
        setError('Não foi possível verificar o status deste WhatsApp.');
      }
      return null;
    }
  }

  async function fetchWahaDevice() {
    try {
      const resp = await api.get('/webhook/whatsapp/device', {
        params: getWahaRequestParams(),
      });
      const data = resp.data;
      const deviceData: DeviceData = {
        id: data.id || '',
        name: data.name || data.pushname || '',
        phone: data.phone || data.me?.id?.user || '',
        imgUrl: data.imgUrl || '',
        isBusiness: data.isBusiness || false,
        device: {
          sessionName: wahaSessionName,
          device_model: data.platform || 'WhatsApp'
        }
      };
      setDeviceData(deviceData);
      console.log('WhatsApp carregado:', deviceData);
    } catch (err) {
      console.error('Erro ao obter dados do WhatsApp:', err);
    }
  }

  function handleWahaFailedStatus(sessionStatus: { status?: string; message?: string | null }) {
    const failedMessage = sessionStatus.message
      || 'Este WhatsApp falhou antes de gerar o QR Code. Tente novamente; se persistir, resetar a conexão pode resolver.';

    console.error('❌ [fetchWahaQRCode] WhatsApp em falha:', sessionStatus);
    setError(toClientWhatsAppMessage(failedMessage));
    setQrcodeBase64('');
    setQrAttempts(10);
    stopQrInterval();
    return true;
  }

  async function fetchWahaQRCode() {
    const currentStatus = statusDataRef.current;
    console.log(`🔍 [fetchWahaQRCode] Tentativas: ${qrAttempts}/20, Connected: ${currentStatus?.connected}`);

    if (isWhatsAppConnectedStatus(currentStatus)) {
      console.log('⚠️ [fetchWahaQRCode] Já conectado, ignorando...');
      return;
    }

    try {
      // 1. Verificar status da conexão do WhatsApp
      console.log('📡 [fetchWahaQRCode] Verificando status do WhatsApp...');
      const sessionStatus = await getWahaSessionStatus();
      console.log('📊 [fetchWahaQRCode] Status do WhatsApp:', sessionStatus);

      // O status FAILED precisa passar pelo fluxo de recuperação, mesmo após várias tentativas.
      if (qrAttempts >= 10 && !sessionStatus.needsStart && !sessionStatus.needsQR && !sessionStatus.connected) {
        console.log('⚠️ [fetchWahaQRCode] Limite de tentativas excedido (10), parando busca...');
        setError('Não foi possível gerar o QR Code. Por favor, tente resetar a conexão.');
        stopQrInterval();
        return;
      }

      // 2. Se a conexão está parada, iniciar automaticamente
      if (sessionStatus.needsStart) {
        console.log('🚀 [fetchWahaQRCode] WhatsApp parado, iniciando automaticamente...');
        const startResult = await startWahaSession();
        console.log('✅ [fetchWahaQRCode] WhatsApp iniciado:', startResult);

        // Aguardar um pouco para a conexão ficar pronta
        await new Promise(resolve => setTimeout(resolve, 2000));

        // Verificar status novamente após iniciar
        const newStatus = await getWahaSessionStatus();
        console.log('📊 [fetchWahaQRCode] Status após iniciar:', newStatus);

        if (newStatus.status === 'FAILED' || newStatus.failed) {
          handleWahaFailedStatus(newStatus);
          return;
        }

        // Se ainda precisa de QR Code, buscar
        if (newStatus.needsQR) {
          console.log('📱 [fetchWahaQRCode] QR Code disponível, buscando...');
          const resp = await api.get('/webhook/whatsapp/qrcode', {
            params: getWahaRequestParams(),
          });
          let qrcode = resp.data.qrcode;

          // Garantir que o QR code tenha o prefixo correto para exibição
          if (qrcode && !qrcode.startsWith('data:')) {
            qrcode = `data:image/png;base64,${qrcode}`;
          }

          console.log('✅ [fetchWahaQRCode] QR Code obtido com sucesso!');
          setQrcodeBase64(qrcode);
          setQrAttempts((prev) => prev + 1);
        } else if (isWhatsAppConnectedStatus(newStatus as any)) {
          console.log('✅ [fetchWahaQRCode] WhatsApp já está conectado!');
          stopQrInterval();
          stopStatusCheckInterval();
          await handleFetchAllData(currentProvider);
          return;
        } else {
          console.log('⏳ [fetchWahaQRCode] WhatsApp iniciado, mas QR Code ainda não disponível. Aguardando próxima tentativa...');
          setQrAttempts((prev) => prev + 1);
        }
      }
      // 3. Se a conexão precisa de QR Code, buscar normalmente
      else if (sessionStatus.needsQR) {
        console.log('📱 [fetchWahaQRCode] WhatsApp precisa de QR Code, buscando...');
        const resp = await api.get('/webhook/whatsapp/qrcode', {
          params: getWahaRequestParams(),
        });
        let qrcode = resp.data.qrcode;

        // Garantir que o QR code tenha o prefixo correto para exibição
        if (qrcode && !qrcode.startsWith('data:')) {
          qrcode = `data:image/png;base64,${qrcode}`;
        }

        console.log('✅ [fetchWahaQRCode] QR Code obtido com sucesso!');
        setQrcodeBase64(qrcode);
        setQrAttempts((prev) => prev + 1);
      }
      // 4. Se já está conectado, parar
      else if (isWhatsAppConnectedStatus(sessionStatus as any)) {
        console.log('✅ [fetchWahaQRCode] WhatsApp já está conectado!');
        stopQrInterval();
        stopStatusCheckInterval();
        await handleFetchAllData(currentProvider);
        return;
      }
      // 5. Se está em estado FAILED, parar a busca e mostrar erro acionável
      else if (sessionStatus.status === 'FAILED' || sessionStatus.failed) {
        handleWahaFailedStatus(sessionStatus);
        return;
      }
      // 5.1. Se está em estado NOT_FOUND, criar e iniciar conexão
      else if (sessionStatus.status === 'NOT_FOUND') {
        console.log('🆕 [fetchWahaQRCode] WhatsApp não encontrado, criando nova conexão...');
        try {
          // Tentar iniciar a conexão (isso vai criar automaticamente)
          const startResult = await startWahaSession();
          console.log('✅ [fetchWahaQRCode] Novo WhatsApp criado e iniciado:', startResult);

          setQrAttempts((prev) => prev + 1);
          setMessage('Novo WhatsApp criado. Aguardando geração do QR Code...');
        } catch (createErr: any) {
          console.error('❌ [fetchWahaQRCode] Erro ao criar novo WhatsApp:', createErr);
          setError('Falha ao criar a conexão deste WhatsApp. Tente novamente.');
          stopQrInterval();
        }
      }
      // 6. Se está em outro estado (STARTING), aguardar próxima tentativa
      else {
        console.log('⏳ [fetchWahaQRCode] WhatsApp em estado:', sessionStatus.status, '- aguardando próxima tentativa...');
        setQrAttempts((prev) => prev + 1);
      }
    } catch (err: any) {
      // Tratar erro de rede (ERR_FAILED) e outros erros sem response
      if (!err.response) {
        console.error('❌ [fetchWahaQRCode] Erro de rede:', err.message || err.code || err.toString());
        setError('Erro de conexão com o servidor. Verifique sua conexão e tente novamente.');
        stopQrInterval();
        return;
      }

      const errorMessage = err.response?.data?.detail || '';

      if (errorMessage.includes('já está conectado') || errorMessage.includes('already connected')) {
        console.log('✅ WhatsApp já está conectado');
        stopQrInterval();
        stopStatusCheckInterval();
        await handleFetchAllData(currentProvider);
        return;
      }

      console.error('❌ [fetchWahaQRCode] Erro:', err.response?.status, errorMessage || 'Sem mensagem de erro');

      // Se a conexão saiu do estado esperado, tente recuperar apenas quando houver falha explícita.
      if (
        err.response?.status === 422
        || (err.response?.status === 409 && errorMessage.includes('falhou'))
      ) {
        console.log('🔧 [fetchWahaQRCode] Estado recuperável detectado, tentando iniciar/reiniciar WhatsApp...');
        try {
          const startResult = await startWahaSession();
          console.log('✅ [fetchWahaQRCode] WhatsApp iniciado/reiniciado como fallback:', startResult);
          setQrAttempts((prev) => prev + 1);
        } catch (startErr: any) {
          console.error('❌ [fetchWahaQRCode] Erro ao recuperar WhatsApp como fallback:', startErr);
          setError('Não foi possível iniciar este WhatsApp. Tente resetar a conexão.');
          stopQrInterval();
        }
      } else if ((err.response?.status === 400 || err.response?.status === 409) && qrAttempts < 10) {
        console.log(`⏳ QR code ainda não disponível, tentativa ${qrAttempts + 1}/10...`);
        setQrAttempts((prev) => prev + 1);
      } else if (err.response?.status === 400 || err.response?.status === 409) {
        console.log('🛑 Limite de tentativas excedido');
        setError('Não foi possível gerar o QR Code. Por favor, tente resetar a conexão.');
        stopQrInterval();
      } else {
        console.log('🛑 Erro real ao gerar QR Code');
        setError('Não foi possível gerar o QR Code para conexão.');
        stopQrInterval();
      }
    }
  }

  // ==========================================
  // Unified WhatsApp functions
  // ==========================================

  async function fetchStatus() {
    // Usar ref para evitar stale closure em setInterval
    const provider = currentProviderRef.current;
    console.log('🔍 [fetchStatus] Canal do ref:', provider);

    if (provider === 'zapi') {
      return await fetchZapiStatus();
    } else if (provider === 'waha') {
      return await fetchWahaStatus();
    } else if (provider === 'meta_cloud') {
      const connection = await fetchCloudConnectionStatus();
      if (!connection) return null;
      return {
        connected: connection.status === 'active',
        state: connection.status,
      };
    }
    console.warn('⚠️ [fetchStatus] Canal inválido ou null:', provider);
    return null;
  }

  async function fetchDeviceData() {
    // Usar ref para evitar stale closure em setInterval
    const provider = currentProviderRef.current;
    console.log('🔍 [fetchDeviceData] Canal do ref:', provider);

    if (provider === 'zapi') {
      await fetchZapiDevice();
    } else if (provider === 'waha') {
      await fetchWahaDevice();
    }
  }

  async function fetchQrCode() {
    // Usar ref para evitar stale closure em setInterval
    const provider = currentProviderRef.current;
    console.log('🔍 [fetchQrCode] Canal do ref:', provider);

    if (provider === 'zapi') {
      await fetchZapiQRCode();
    } else if (provider === 'waha') {
      await fetchWahaQRCode();
    }
  }

  function startQrInterval() {
    if (qrIntervalRef.current) {
      clearInterval(qrIntervalRef.current);
    }
    qrIntervalRef.current = setInterval(() => {
      fetchQrCode();
    }, 15000);
  }

  function stopQrInterval() {
    if (qrIntervalRef.current) {
      clearInterval(qrIntervalRef.current);
      qrIntervalRef.current = null;
    }
  }

  function startStatusCheckInterval() {
    // Parar intervalo existente se houver
    if (statusCheckIntervalRef.current) {
      clearInterval(statusCheckIntervalRef.current);
    }

    console.log('🔄 Iniciando polling de status (verifica a cada 3 segundos)...');

    // Verificar status a cada 3 segundos para detectar quando conectar (mais rápido)
    statusCheckIntervalRef.current = setInterval(async () => {
      try {
        console.log('🔍 [Polling] Verificando status...');

        const status = await fetchStatus();
        console.log('📊 Status verificado:', isWhatsAppConnectedStatus(status) ? 'CONECTADO ✅' : 'desconectado ⏳');

        if (isWhatsAppConnectedStatus(status)) {
          console.log('🎉 Conexão detectada! Atualizando dados...');

          // Parar intervalos primeiro
          stopQrInterval();
          stopStatusCheckInterval();

          // Atualizar todos os states
          setStatusData({ ...status, connected: true }); // Force new object reference
          setQrcodeBase64(''); // Limpar QR code
          setQrAttempts(0); // Resetar tentativas
          setMessage('✅ WhatsApp conectado com sucesso!');

          // Buscar dados do device
          await fetchDeviceData();

          console.log('✅ UI atualizada com sucesso!');
        }
      } catch (err) {
        console.error('❌ Erro ao verificar status no polling:', err);
      }
    }, 3000); // Reduzido de 5s para 3s
  }

  function stopStatusCheckInterval() {
    if (statusCheckIntervalRef.current) {
      clearInterval(statusCheckIntervalRef.current);
      statusCheckIntervalRef.current = null;
    }
  }

  async function handleFetchAllData(provider?: Provider, forceRefresh: boolean = false) {
    const providerToUse = provider || currentProvider;
    // Não limpar states se estiver apenas atualizando (já conectado)
    const isUpdate = isWhatsAppConnectedStatus(statusData);

    if (providerToUse !== 'meta_cloud' && !isUpdate) {
      clearStates();
    }

    setIsLoading(true);

    try {
      let status: StatusData | null = null;


      if (providerToUse === 'meta_cloud') {
        await fetchCloudConnectionStatus();
        stopQrInterval();
        stopStatusCheckInterval();
        return;
      }

      {
        console.log('🔍 Verificando status normalmente...');
        console.log(`   - forceRefresh: ${forceRefresh}`);
        console.log(`   - canal: ${providerToUse}`);
        console.log(`   - statusData presente: ${!!statusData}`);

        if (providerToUse === 'zapi') {
          status = await fetchZapiStatus();
        } else if (providerToUse === 'waha') {
          status = await fetchWahaStatus();
          console.log(`   - Status retornado: connected=${status?.connected}, state=${status?.state}`);
        }
      }

      console.log(`📊 Status final para processamento: connected=${status?.connected}, state=${status?.state}`);

      if (status) {
        if (isWhatsAppConnectedStatus(status)) {
          console.log('✅ Branch: WhatsApp CONECTADO');
          // Se conectado, buscar dados do device
          if (providerToUse === 'zapi') {
            await fetchZapiDevice();
          } else if (providerToUse === 'waha') {
            await fetchWahaDevice();
          }

          // Parar todos os intervalos quando conectado
          stopQrInterval();
          stopStatusCheckInterval();

          // Limpar QR Code quando conectado
          setQrcodeBase64('');
          setQrAttempts(0);

          console.log('✅ WhatsApp conectado com sucesso!');
        } else {
          // Se desconectado, buscar QR Code
          console.log('❌ Branch: WhatsApp DESCONECTADO');
          console.log('⏳ WhatsApp desconectado, buscando QR Code...');
          console.log(`📊 Estado atual: qrAttempts=${qrAttempts}, forceRefresh=${forceRefresh}, canal=${providerToUse}`);


          if (providerToUse === 'zapi') {
            await fetchZapiQRCode();
          } else if (providerToUse === 'waha') {
            console.log(`🔍 Chamando fetchWahaQRCode com qrAttempts=${qrAttempts}`);
            await fetchWahaQRCode();
          }

          // Iniciar intervalo de atualização do QR
          console.log('🔄 Iniciando intervalo de atualização de QR Code');
          startQrInterval();

          // Iniciar polling de status para detectar quando conectar
          startStatusCheckInterval();
        }
      }
    } catch (error) {
      console.error('Erro em handleFetchAllData:', error);
      setError('Erro ao carregar dados da conexão.');
    } finally {
      setIsLoading(false);
    }
  }

  // ==========================================
  // CONNECT HANDLERS
  // ==========================================

  async function handleConnectZapi(e: React.FormEvent) {
    e.preventDefault();
    clearStates();
    setIsLoading(true);

    try {
      const resp = await api.post('/webhook/whatsapp/connect', {
        instance_id: instanceId,
        instance_token: instanceToken,
      });
      setMessage(toClientWhatsAppMessage(resp.data.message) || 'WhatsApp configurado com sucesso!');
      setHasConfig(true);
      setCurrentProvider('zapi');
      setSelectedProvider(null);
      await handleFetchAllData('zapi');
    } catch (err: any) {
      console.error('Erro ao salvar configuração do WhatsApp legado:', err);
      setError('Erro ao salvar as configurações deste WhatsApp. Verifique as credenciais.');
    } finally {
      setIsLoading(false);
    }
  }


  async function handleConnectWaha(e: React.FormEvent) {
    e.preventDefault();
    clearStates();
    setIsLoading(true);

    try {
      console.log('🚀 [handleConnectWaha] Criando conexão segura do WhatsApp');
      const result = await connectWaha();
      console.log('✅ [handleConnectWaha] WhatsApp conectado:', result);

      setWahaSessionName(result.session_name);
      setHasWahaConfig(true);
      setCurrentProvider('waha');
      currentProviderRef.current = 'waha';
      setSelectedProvider(null);

      // Buscar todos os dados do WhatsApp
      await handleFetchAllData('waha');
      setMessage(toClientWhatsAppMessage(result.message) || 'WhatsApp configurado com sucesso!');
    } catch (err: any) {
      console.error('❌ [handleConnectWaha] Erro ao conectar WhatsApp:', err);
      const errorDetail = err.response?.data?.detail;
      const errorMessage = Array.isArray(errorDetail)
        ? errorDetail.map(err => err.msg).join(', ')
        : typeof errorDetail === 'string'
          ? errorDetail
          : 'Erro ao conectar este WhatsApp.';
      setError(toClientWhatsAppMessage(errorMessage));
    } finally {
      setIsLoading(false);
    }
  }

  async function handleSelectMetaCloud() {
    setError('');
    setMessage('');
    stopQrInterval();
    stopStatusCheckInterval();
    setCurrentProvider(null);
    currentProviderRef.current = null;
    setSelectedProvider('meta_cloud');
    setCloudBootstrap(null);
    setIsCloudBootstrapLoading(true);

    try {
      const bootstrap = await getWhatsAppCloudBootstrap();
      setCloudBootstrap(bootstrap);

      if (!bootstrap.available || !bootstrap.app_id || !bootstrap.configuration_id) {
        return;
      }

      await loadFacebookSdk(bootstrap.app_id, bootstrap.graph_api_version);
    } catch (cloudError: any) {
      setError(getCloudApiErrorMessage(
        cloudError,
        'Não foi possível preparar o cadastro da Meta. A conexão por QR Code continua disponível.',
      ));
    } finally {
      setIsCloudBootstrapLoading(false);
    }
  }

  async function handleConnectMetaCloud(e: React.FormEvent) {
    e.preventDefault();
    setError('');
    setMessage('');

    const bootstrap = cloudBootstrap;
    if (!bootstrap?.available || !bootstrap.app_id || !bootstrap.configuration_id) {
      setError(describeMissingCloudConfiguration(bootstrap?.missing_configuration || []));
      return;
    }

    if (window.location.protocol !== 'https:') {
      setError(`Para conectar com a Meta, acesse ${window.location.origin}/whatsapp. O Facebook exige uma conexão HTTPS.`);
      return;
    }

    setIsLoading(true);

    try {
      let facebookSdk = window.FB;
      if (!facebookSdk) {
        facebookSdk = await loadFacebookSdk(
          bootstrap.app_id,
          bootstrap.graph_api_version,
        );
      }
      const signup = await startEmbeddedSignup(
        facebookSdk,
        bootstrap.configuration_id,
        cloudSignupMode,
      );

      const connection = await completeWhatsAppCloudSignup({
        code: signup.code,
        business_id: signup.selection.businessId,
        waba_id: signup.selection.wabaId,
        phone_number_id: signup.selection.phoneNumberId,
        coexistence: signup.selection.coexistence,
      });

      applyCloudConnection(connection);
      setHasMetaCloudConfig(true);
      setCurrentProvider('meta_cloud');
      currentProviderRef.current = 'meta_cloud';
      setSelectedProvider(null);
      setCloudSignupMode('new_number');
      setMessage(connection.status === 'active'
        ? 'API Oficial da Meta conectada e validada com sucesso.'
        : 'Cadastro recebido. Valide a conexão para liberar o WhatsApp.');
    } catch (cloudError: any) {
      const refreshedConnection = await fetchCloudConnectionStatus(true);
      if (refreshedConnection) {
        if (refreshedConnection.configured) {
          setHasMetaCloudConfig(true);
          setCurrentProvider('meta_cloud');
          currentProviderRef.current = 'meta_cloud';
          setSelectedProvider(null);
        }
      }
      setError(getCloudApiErrorMessage(
        cloudError,
        'Não foi possível concluir a conexão com a Meta.',
      ));
    } finally {
      setIsLoading(false);
    }
  }

  async function handleValidateCloudConnection() {
    setError('');
    setMessage('');
    setIsLoading(true);

    try {
      const connection = await validateWhatsAppCloudConnection();
      applyCloudConnection(connection);
      setMessage(connection.status === 'active'
        ? 'A Meta confirmou que este WhatsApp está pronto para uso.'
        : 'A validação foi atualizada. Revise o status da conexão.');
    } catch (cloudError: any) {
      await fetchCloudConnectionStatus(true);
      setError(getCloudApiErrorMessage(
        cloudError,
        'Não foi possível validar esta conexão com a Meta.',
      ));
    } finally {
      setIsLoading(false);
    }
  }

  // ==========================================
  // DISCONNECT/RESET HANDLERS
  // ==========================================

  async function handleDisconnect() {
    const providerToDisconnect: Provider = disconnectProvider || currentProvider;
    setShowDisconnectModal(false);
    setDisconnectProvider(null);

    if (!providerToDisconnect) return;

    setIsLoading(true);
    setError('');
    setMessage('');

    try {
      if (providerToDisconnect === 'meta_cloud') {
        await disconnectWhatsAppCloud();
        applyCloudConnection(null);
        setHasMetaCloudConfig(false);
        setCloudSignupMode('new_number');

        const configSnapshot = await fetchWhatsAppConfig();
        if (currentProvider === 'meta_cloud') {
          const nextProvider: Provider = configSnapshot.hasWahaConfig
            ? 'waha'
            : null;
          setCurrentProvider(nextProvider);
          currentProviderRef.current = nextProvider;
        }

        setSelectedProvider(null);
        setMessage(configSnapshot.hasWahaConfig
          ? 'A API Oficial foi desconectada. A conexão por QR Code continua disponível.'
          : 'A API Oficial foi desconectada desta empresa. O número permanece cadastrado na Meta.');
      } else if (providerToDisconnect === 'waha') {
        console.log('🔄 Desconectando WhatsApp...');
        const resp = await api.get('/webhook/whatsapp/disconnect', {
          params: getWahaRequestParams(),
        });
        const disconnectedStatus = { connected: false, state: 'SCAN_QR_CODE' };
        statusDataRef.current = disconnectedStatus;
        setStatusData(disconnectedStatus);
        setDeviceData(null);
        setQrcodeBase64('');
        setQrAttempts(0);

        if (currentProvider === 'waha') {
          currentProviderRef.current = 'waha';
          await fetchWahaQRCode();
          startQrInterval();
          startStatusCheckInterval();
        }

        setMessage(toClientWhatsAppMessage(resp.data.message)
          || (cloudConnection?.configured
            ? 'A conexão por QR Code foi desconectada. A API Oficial continua ativa.'
            : 'WhatsApp desconectado com sucesso.'));
      } else {
        const resp = await api.get('/webhook/whatsapp/disconnect');
        setMessage(toClientWhatsAppMessage(resp.data.message) || 'WhatsApp desconectado com sucesso!');
        await new Promise(resolve => setTimeout(resolve, 500));
        await handleFetchAllData('zapi', true);
      }
    } catch (err) {
      setError(providerToDisconnect === 'meta_cloud'
        ? 'Erro ao desconectar a API Oficial da Meta.'
        : 'Erro ao desconectar a conexão por QR Code.');
      console.error(err);
    } finally {
      setIsLoading(false);
    }
  }

  async function handleResetConfig() {
    setShowResetModal(false);
    setIsLoading(true);
    setError('');
    setMessage('');

    try {
      if (currentProvider === 'zapi') {
        const resp = await api.post('/webhook/whatsapp/reset');
        const successMessage = toClientWhatsAppMessage(resp.data.message) || 'WhatsApp resetado com sucesso!';
        setHasConfig(false);
        setInstanceId('');
        setInstanceToken('');
        setCurrentProvider(null);
        currentProviderRef.current = null;
        stopQrInterval();
        stopStatusCheckInterval();
        clearStates();
        setMessage(successMessage);
        return;
      }

      // O reset desta tela é exclusivamente da conexão por QR Code.
      const resp = await api.post('/webhook/whatsapp/reset', undefined, {
        params: getWahaRequestParams(),
      });
      const successMessage = toClientWhatsAppMessage(resp.data.message)
        || (cloudConnection?.configured
          ? 'A conexão por QR Code foi removida. A API Oficial continua ativa.'
          : 'WhatsApp resetado com sucesso!');
      setHasWahaConfig(false);
      setWahaSessionName('');
      stopQrInterval();
      stopStatusCheckInterval();
      clearStates();
      setMessage(successMessage);

      if (currentProvider === 'waha') {
        const nextProvider: Provider = cloudConnection?.configured || hasMetaCloudConfig
          ? 'meta_cloud'
          : null;
        setCurrentProvider(nextProvider);
        currentProviderRef.current = nextProvider;
      }
    } catch (err) {
      setError('Erro ao resetar a configuração.');
      console.error(err);
    } finally {
      setIsLoading(false);
    }
  }

  async function handleManualRetry() {
    setError('');
    setMessage('');
    setQrAttempts(0);
    setQrcodeBase64('');
    if (qrIntervalRef.current) {
      clearInterval(qrIntervalRef.current);
      qrIntervalRef.current = null;
    }
    await fetchQrCode();
    if (qrAttempts < 3 && !isWhatsAppConnectedStatus(statusData)) {
      startQrInterval();
    }
  }

  async function handleRefreshQRCode() {
    // Função específica para refresh de QR Code
    const provider = currentProviderRef.current;
    console.log(`🔄 Atualizando QR Code do canal ${provider?.toUpperCase()}...`);
    setError('');
    setMessage('');
    setQrcodeBase64('');

    // Resetar contadores de tentativas
    setQrAttempts(0);

    // Parar intervalos existentes completamente
    stopQrInterval();
    stopStatusCheckInterval();

    setIsLoading(true);

    try {
      // Buscar novo QR Code baseado no canal
      if (provider === 'waha') {
        console.log('🔄 [handleRefreshQRCode] Buscando novo QR Code do WhatsApp...');
        await fetchWahaQRCode();

        // Aguardar um pouco e verificar se obteve QR Code
        setTimeout(() => {
          if (qrcodeBase64) {
            console.log('✅ [handleRefreshQRCode] QR Code obtido, reiniciando intervalos...');
            startQrInterval();
            startStatusCheckInterval();
            setMessage('QR Code atualizado! Escaneie para conectar.');
          } else {
            console.log('⏳ [handleRefreshQRCode] QR Code ainda não disponível, iniciando intervalos para continuar tentando...');
            startQrInterval();
            startStatusCheckInterval();
            setMessage('Aguardando geração do QR Code...');
          }
        }, 500);
      }
    } catch (error) {
      console.error('Erro ao atualizar QR Code:', error);
      setError('Erro ao atualizar QR Code. Tente novamente.');

      // Mesmo com erro, tentar reiniciar intervalos para continuar tentando
      if (provider === 'waha') {
        console.log('🔧 [handleRefreshQRCode] Erro detectado, reiniciando intervalos para continuar tentando...');
        startQrInterval();
        startStatusCheckInterval();
      }
    } finally {
      setIsLoading(false);
    }
  }

  function handleSelectWaha() {
    clearStates();
    stopQrInterval();
    stopStatusCheckInterval();
    setCurrentProvider(null);
    currentProviderRef.current = null;
    setSelectedProvider('waha');
  }

  function handleCloseProviderSetup() {
    setSelectedProvider(null);
    setError('');
    setCloudBootstrap(null);
    setCloudSignupMode('new_number');

      const fallbackProvider: Provider = cloudConnection?.configured || hasMetaCloudConfig
      ? 'meta_cloud'
      : hasWahaConfig
        ? 'waha'
        : hasConfig
          ? 'zapi'
          : null;
    setCurrentProvider(fallbackProvider);
    currentProviderRef.current = fallbackProvider;
  }

  async function handleManageProvider(provider: ConfigurableProvider) {
    setError('');
    setMessage('');
    setSelectedProvider(null);
    setCurrentProvider(provider);
    currentProviderRef.current = provider;

    if (provider === 'meta_cloud') {
      await handleFetchAllData('meta_cloud', true);
      return;
    }

    await handleFetchAllData('waha', true);
  }

  function requestProviderDisconnect(provider: ConfigurableProvider) {
    setDisconnectProvider(provider);
    setShowDisconnectModal(true);
  }

  // ==========================================
  // INITIALIZATION
  // ==========================================

  useEffect(() => {
    async function initialize() {
      setIsLoading(true);

      console.log('🚀 Inicializando detecção dos canais...');

      // `/whatsapp/config` informa os dois providers. O status oficial continua
      // sendo consultado em sua rota dedicada para preservar o OAuth existente.
      const configSnapshot = await fetchWhatsAppConfig();
      const cloudStatus = await fetchCloudConnectionStatus(true);
      const hasMetaCloudProvider = Boolean(
        cloudStatus?.configured || configSnapshot.hasMetaCloudConfig,
      );

      const preferredProvider: Provider = configSnapshot.provider === 'meta_cloud'
        && hasMetaCloudProvider
        ? 'meta_cloud'
        : configSnapshot.provider === 'waha' && configSnapshot.hasWahaConfig
          ? 'waha'
          : hasMetaCloudProvider
            ? 'meta_cloud'
            : configSnapshot.hasWahaConfig
              ? 'waha'
              : configSnapshot.provider === 'zapi' && configSnapshot.hasConfig
                ? 'zapi'
                : null;

      setCurrentProvider(preferredProvider);
      currentProviderRef.current = preferredProvider;

      if (configSnapshot.hasWahaConfig) {
        const wahaStatus = await fetchWahaStatus(true);
        if (isWhatsAppConnectedStatus(wahaStatus)) {
          await fetchWahaDevice();
        } else if (preferredProvider === 'waha') {
          await fetchWahaQRCode();
          startQrInterval();
          startStatusCheckInterval();
        }
      }

      console.log('📡 Canais carregados:', {
        preferredProvider,
        metaCloud: hasMetaCloudProvider,
        waha: configSnapshot.hasWahaConfig,
      });
      setIsLoading(false);
    }

    initialize();

    return () => {
      stopQrInterval();
      stopStatusCheckInterval();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const webhookUrl = currentProvider === 'zapi'
    ? `${window.location.origin}/webhook/${instanceId}`
    : currentProvider === 'waha'
      ? `${window.location.origin}/webhook/${wahaSessionName}`
      : '';

  const rawSessionStatus = statusData?.state || statusData?.status;
  const hasCloudConfig = Boolean(cloudConnection?.configured || hasMetaCloudConfig);
  const cloudConnected = cloudConnection?.status === 'active';
  const wahaConnected = isWhatsAppConnectedStatus(statusData);
  const isCloudProvider = currentProvider === 'meta_cloud';
  const hasActiveProvider = isCloudProvider
    ? hasCloudConfig
    : currentProvider === 'waha'
      ? hasWahaConfig
      : currentProvider === 'zapi'
        ? hasConfig
        : false;
  const isConfiguringWhatsApp = Boolean(selectedProvider && !currentProvider);
  const isConnected = isCloudProvider
    ? cloudConnected
    : wahaConnected;
  const cloudStatusCopy = getCloudStatusCopy(cloudConnection);
  const wahaStatusCopy = getWhatsAppStatusCopy(
    wahaConnected,
    rawSessionStatus,
    hasWahaConfig,
    selectedProvider === 'waha' && !hasWahaConfig,
  );
  const statusCopy = isCloudProvider || selectedProvider === 'meta_cloud'
    ? getCloudStatusCopy(cloudConnection)
    : getWhatsAppStatusCopy(
      isConnected,
      rawSessionStatus,
      hasActiveProvider,
      isConfiguringWhatsApp,
    );
  const statusLabel = statusCopy.label;
  const stateLabel = statusCopy.helper;
  const connectedProviderCount = Number(cloudConnected) + Number(wahaConnected);
  const configuredProviderCount = Number(hasCloudConfig) + Number(hasWahaConfig);
  const globalStatusCopy: ClientStatusCopy = connectedProviderCount > 0
    ? {
      label: connectedProviderCount === 2 ? '2 canais conectados' : '1 canal conectado',
      helper: connectedProviderCount === 2
        ? 'API Oficial e QR Code estão operacionais.'
        : 'O outro canal continua disponível para conexão.',
      tone: 'success',
    }
    : configuredProviderCount > 0
      ? {
        label: 'Conexão pendente',
        helper: 'Existe um canal configurado que precisa ser conectado.',
        tone: 'warning',
      }
      : {
        label: 'Nenhum canal conectado',
        helper: 'Conecte a API Oficial, o QR Code ou ambos.',
        tone: 'neutral',
      };
  const providerLabel = hasCloudConfig && hasWahaConfig
    ? 'Meta + QR Code'
    : hasCloudConfig
      ? 'API Oficial da Meta'
      : hasWahaConfig
        ? 'Conexão por QR Code'
        : 'Canais independentes';
  const activeWhatsAppLabel = isCloudProvider
    ? cloudConnection?.display_phone_number || cloudConnection?.verified_name || 'WhatsApp oficial'
    : deviceData?.phone || deviceData?.name || (hasActiveProvider ? 'WhatsApp atual' : 'Novo WhatsApp');
  const currentWhatsAppDetail = hasActiveProvider
    ? isCloudProvider
      ? cloudConnection?.verified_name || 'Número cadastrado na Meta'
      : activeWhatsAppLabel
    : selectedProvider
      ? 'Configuração em andamento'
      : 'Aguardando conexão';
  const qrInstruction = 'Abra o WhatsApp em Dispositivos conectados e escaneie o código.';

  const pageClass = isDark ? 'bg-brand text-white' : 'bg-brand-canvas text-brand';
  const panelClass = isDark
    ? 'border-white/10 bg-white/[0.06] shadow-[0_22px_55px_rgba(0,0,0,0.22)]'
    : 'border-brand/10 bg-white shadow-[0_22px_55px_rgba(2,3,35,0.08)]';
  const softPanelClass = isDark ? 'border-white/10 bg-white/[0.05]' : 'border-brand/10 bg-brand-canvas';
  const mutedClass = isDark ? 'text-white/55' : 'text-brand/55';
  const subtleClass = isDark ? 'text-white/40' : 'text-brand/40';
  const getStatusBadgeClass = (copy: ClientStatusCopy) => copy.tone === 'success'
    ? isDark
      ? 'bg-emerald-400/10 text-emerald-200 ring-emerald-400/25'
      : 'bg-emerald-50 text-emerald-700 ring-emerald-200'
    : copy.tone === 'danger'
      ? isDark
        ? 'bg-red-400/10 text-red-200 ring-red-400/25'
        : 'bg-red-50 text-red-700 ring-red-200'
      : copy.tone === 'warning'
        ? isDark
          ? 'bg-amber-400/10 text-amber-200 ring-amber-400/25'
          : 'bg-amber-50 text-amber-700 ring-amber-200'
        : isDark
          ? 'bg-white/10 text-white/70 ring-white/10'
          : 'bg-brand-canvas text-brand/70 ring-brand/10';
  const getStatusDotClass = (copy: ClientStatusCopy) => copy.tone === 'success'
    ? 'bg-emerald-500'
    : copy.tone === 'danger'
      ? 'bg-red-500'
      : copy.tone === 'warning'
        ? 'bg-amber-500'
        : isDark ? 'bg-white/35' : 'bg-brand/35';
  const statusBadgeClass = getStatusBadgeClass(statusCopy);
  const statusDotClass = getStatusDotClass(statusCopy);
  const globalStatusBadgeClass = getStatusBadgeClass(globalStatusCopy);
  const globalStatusDotClass = getStatusDotClass(globalStatusCopy);

  const operationSteps = (isCloudProvider || selectedProvider === 'meta_cloud')
    ? [
      {
        label: 'Cadastrar com a Meta',
        helper: cloudConnection?.configured ? activeWhatsAppLabel : 'Autorize a empresa e selecione o número',
        done: Boolean(cloudConnection?.configured),
        active: selectedProvider === 'meta_cloud' && !cloudConnection?.configured,
      },
      {
        label: 'Validar API Oficial',
        helper: isConnected ? 'Acesso e webhook confirmados' : cloudConnection?.configured ? 'Aguardando validação' : 'Disponível após o cadastro',
        done: isConnected,
        active: Boolean(cloudConnection?.configured && !isConnected),
      },
      {
        label: 'Liberar operação',
        helper: isConnected ? 'Chat e automações podem usar o canal' : 'Disponível após validar',
        done: isConnected,
        active: false,
      },
    ]
    : [
      {
        label: 'Configurar WhatsApp',
        helper: hasActiveProvider ? activeWhatsAppLabel : 'Defina este WhatsApp',
        done: hasActiveProvider,
        active: selectedProvider === 'waha' && !hasActiveProvider,
      },
      {
        label: 'Parear no celular',
        helper: isConnected ? 'Leitura confirmada' : hasActiveProvider ? 'QR Code ou código disponível' : 'Aguardando configuração',
        done: isConnected,
        active: hasActiveProvider && !isConnected,
      },
      {
        label: 'Liberar operação',
        helper: isConnected ? 'Chat e automações podem usar o canal' : 'Disponível após conectar',
        done: isConnected,
        active: false,
      },
    ];

  const summaryCards = [
    {
      label: 'Conexões',
      value: globalStatusCopy.label,
      helper: `${configuredProviderCount}/2 configuradas`,
      icon: Activity,
    },
    {
      label: 'API Oficial',
      value: cloudStatusCopy.label,
      helper: cloudConnection?.display_phone_number || 'Disponível para conectar',
      icon: ShieldCheck,
    },
    {
      label: 'QR Code',
      value: wahaStatusCopy.label,
      helper: deviceData?.phone || wahaSessionName || 'Disponível para conectar',
      icon: Wifi,
    },
  ];

  const renderOperationChecklist = () => (
    <div className="space-y-2">
      {operationSteps.map((step) => (
        <div
          key={step.label}
          className={`flex items-start gap-3 rounded-2xl border p-3 ${step.active
            ? isDark ? 'border-amber-400/20 bg-amber-400/10' : 'border-amber-200 bg-amber-50'
            : softPanelClass
            }`}
        >
          <div className={`mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-xl ${step.done
            ? isDark ? 'bg-emerald-400/10 text-emerald-200' : 'bg-emerald-50 text-emerald-700'
            : step.active
              ? isDark ? 'bg-amber-400/10 text-amber-200' : 'bg-amber-100 text-amber-700'
              : isDark ? 'bg-white/10 text-white/45' : 'bg-white text-brand/45'
            }`}
          >
            {step.done ? <CheckCircle2 className="h-4 w-4" /> : step.active ? <Clock3 className="h-4 w-4" /> : <span className="h-2 w-2 rounded-full bg-current" />}
          </div>
          <div className="min-w-0">
            <p className="text-sm font-semibold">{step.label}</p>
            <p className={`mt-0.5 text-xs leading-relaxed ${mutedClass}`}>{step.helper}</p>
          </div>
        </div>
      ))}
    </div>
  );

  const renderOperationPanel = () => (
    <aside className={`rounded-2xl border p-4 sm:p-5 ${panelClass}`}>
      <div className="mb-4 flex items-start justify-between gap-3">
        <div>
          <div className={`mb-1 text-[10px] font-semibold uppercase ${subtleClass}`}>
            Operação
          </div>
          <h2 className="text-lg font-semibold">Canal selecionado</h2>
          <p className={`mt-1 text-sm ${mutedClass}`}>As ações abaixo afetam apenas {activeWhatsAppLabel}.</p>
        </div>
        <span className={`inline-flex shrink-0 items-center gap-1 rounded-full px-2.5 py-1 text-xs font-semibold ring-1 ring-inset ${statusBadgeClass}`}>
          <span className={`h-2 w-2 rounded-full ${statusDotClass}`} />
          {statusLabel}
        </span>
      </div>

      {renderOperationChecklist()}

      {hasActiveProvider && !isLoading && (
        <div className={`mt-4 rounded-2xl border p-3 ${softPanelClass}`}>
          <p className={`mb-3 text-[10px] font-semibold uppercase ${subtleClass}`}>
            Ações
          </p>
          <div className="space-y-2">
            <button
              type="button"
              onClick={() => {
                if (currentProvider === 'meta_cloud') {
                  handleValidateCloudConnection();
                } else if (currentProvider === 'waha' && !isConnected) {
                  handleRefreshQRCode();
                } else {
                  handleFetchAllData(undefined, true);
                }
              }}
              disabled={isLoading}
              className={agentivePrimaryButtonClass('w-full px-4 py-2.5 font-semibold')}
            >
              {currentProvider === 'meta_cloud' ? <BadgeCheck className="h-4 w-4" /> : <RefreshCcw className="h-4 w-4" />}
              {currentProvider === 'meta_cloud'
                ? 'Validar com a Meta'
                : currentProvider === 'waha' && !isConnected
                  ? 'Atualizar QR Code deste WhatsApp'
                  : 'Atualizar este WhatsApp'}
            </button>

            {(isConnected || (isCloudProvider && cloudConnection?.configured)) && (
              <button
                type="button"
                onClick={() => {
                  if (currentProvider === 'meta_cloud' || currentProvider === 'waha') {
                    requestProviderDisconnect(currentProvider);
                  } else {
                    setShowDisconnectModal(true);
                  }
                }}
                disabled={isLoading}
                className={`inline-flex w-full items-center justify-center gap-2 rounded-xl border px-4 py-2.5 text-sm font-semibold transition disabled:opacity-50 ${isDark
                  ? 'border-amber-400/20 bg-amber-400/10 text-amber-200 hover:bg-amber-400/15'
                  : 'border-amber-200 bg-amber-50 text-amber-700 hover:bg-amber-100'
                  }`}
              >
                <Power className="h-4 w-4" />
                {isCloudProvider ? 'Desconectar API Oficial' : 'Desconectar este WhatsApp'}
              </button>
            )}

            {(currentProvider === 'zapi' || currentProvider === 'waha') && (
              <button
                type="button"
                onClick={() => setShowResetModal(true)}
                disabled={isLoading}
                className={`inline-flex w-full items-center justify-center gap-2 rounded-xl border px-4 py-2.5 text-sm font-semibold transition disabled:opacity-50 ${isDark
                  ? 'border-red-400/20 bg-red-400/10 text-red-200 hover:bg-red-400/15'
                  : 'border-red-200 bg-red-50 text-red-700 hover:bg-red-100'
                  }`}
              >
                <RotateCcw className="h-4 w-4" />
                Resetar este WhatsApp
              </button>
            )}
          </div>
        </div>
      )}
    </aside>
  );

  const renderProviderOverview = () => (
    <section className={`rounded-2xl border p-4 sm:p-5 ${panelClass}`}>
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <div className={`mb-2 text-[10px] font-semibold uppercase ${subtleClass}`}>
            Canais da empresa
          </div>
          <h2 className="text-xl font-semibold sm:text-2xl">Conexões independentes</h2>
          <p className={`mt-2 max-w-3xl text-sm leading-relaxed ${mutedClass}`}>
            Use a API Oficial da Meta e a conexão por QR Code ao mesmo tempo. Cada canal tem status e gerenciamento próprios.
          </p>
        </div>
        <span className={`inline-flex w-fit shrink-0 items-center gap-1 rounded-full px-2.5 py-1 text-xs font-semibold ring-1 ring-inset ${globalStatusBadgeClass}`}>
          <span className={`h-2 w-2 rounded-full ${globalStatusDotClass}`} />
          {configuredProviderCount}/2 configuradas
        </span>
      </div>

      <div className="mt-5 grid gap-3 lg:grid-cols-2">
        <article className={`flex min-h-[224px] flex-col rounded-2xl border p-4 transition ${currentProvider === 'meta_cloud'
          ? isDark ? 'border-white/25 bg-white/10' : 'border-brand/25 bg-white shadow-flat'
          : softPanelClass
          }`}>
          <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
            <div className="flex min-w-0 items-start gap-3">
              <div className={`grid h-11 w-11 shrink-0 place-items-center rounded-xl ${isDark ? 'bg-white/10 text-white' : 'bg-brand text-white'}`}>
                <Cloud className="h-5 w-5" />
              </div>
              <div className="min-w-0">
                <h3 className="text-base font-semibold">API Oficial da Meta</h3>
                <p className={`mt-1 text-sm leading-relaxed ${mutedClass}`}>
                  OAuth oficial para mensagens, templates e automações.
                </p>
              </div>
            </div>
            <span className={`inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-1 text-[11px] font-semibold ring-1 ring-inset ${getStatusBadgeClass(cloudStatusCopy)}`}>
              <span className={`h-2 w-2 rounded-full ${getStatusDotClass(cloudStatusCopy)}`} />
              {cloudStatusCopy.label}
            </span>
          </div>

          <div className={`mt-4 rounded-xl border px-3 py-2.5 ${softPanelClass}`}>
            <p className={`text-[10px] font-semibold uppercase ${subtleClass}`}>Número oficial</p>
            <p className="mt-1 truncate text-sm font-semibold">
              {cloudConnection?.display_phone_number || cloudConnection?.verified_name || 'Nenhum número conectado'}
            </p>
          </div>

          <div className="mt-4 flex w-full flex-col gap-2 sm:w-auto sm:flex-row sm:self-start">
            <button
              type="button"
              onClick={() => {
                if (hasCloudConfig) {
                  handleManageProvider('meta_cloud');
                } else {
                  handleSelectMetaCloud();
                }
              }}
              disabled={isLoading}
              className={agentivePrimaryButtonClass('w-full px-4 py-2.5 font-semibold sm:w-auto')}
            >
              {hasCloudConfig ? <BadgeCheck className="h-4 w-4" /> : <Cloud className="h-4 w-4" />}
              {hasCloudConfig ? 'Gerenciar API Oficial' : 'Conectar com a Meta'}
            </button>
            {cloudConnected && (
              <Link
                to="/whatsapp/templates"
                className={agentiveSecondaryButtonClass(isDark, 'w-full px-4 py-2.5 font-semibold sm:w-auto')}
              >
                <FileText className="h-4 w-4" />
                Gerenciar templates
              </Link>
            )}
          </div>
        </article>

        <article className={`flex min-h-[224px] flex-col rounded-2xl border p-4 transition ${currentProvider === 'waha'
          ? isDark ? 'border-white/25 bg-white/10' : 'border-brand/25 bg-white shadow-flat'
          : softPanelClass
          }`}>
          <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
            <div className="flex min-w-0 items-start gap-3">
              <div className={`grid h-11 w-11 shrink-0 place-items-center rounded-xl ${isDark ? 'bg-white/10 text-white' : 'bg-brand text-white'}`}>
                <QrCode className="h-5 w-5" />
              </div>
              <div className="min-w-0">
                <h3 className="text-base font-semibold">Conexão por QR Code</h3>
                <p className={`mt-1 text-sm leading-relaxed ${mutedClass}`}>
                  Pareamento por QR Code para atendimento e automações.
                </p>
              </div>
            </div>
            <span className={`inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-1 text-[11px] font-semibold ring-1 ring-inset ${getStatusBadgeClass(wahaStatusCopy)}`}>
              <span className={`h-2 w-2 rounded-full ${getStatusDotClass(wahaStatusCopy)}`} />
              {wahaStatusCopy.label}
            </span>
          </div>

          <div className={`mt-4 rounded-xl border px-3 py-2.5 ${softPanelClass}`}>
            <p className={`text-[10px] font-semibold uppercase ${subtleClass}`}>WhatsApp pareado</p>
            <p className="mt-1 truncate text-sm font-semibold">
              {deviceData?.phone || deviceData?.name || wahaSessionName || 'Nenhum WhatsApp conectado'}
            </p>
          </div>

          <button
            type="button"
            onClick={() => {
              if (hasWahaConfig) {
                handleManageProvider('waha');
              } else {
                handleSelectWaha();
              }
            }}
            disabled={isLoading}
            className={agentiveSecondaryButtonClass(isDark, 'mt-4 w-full px-4 py-2.5 font-semibold sm:w-auto sm:self-start')}
          >
            {hasWahaConfig ? <RefreshCcw className="h-4 w-4" /> : <QrCode className="h-4 w-4" />}
            {hasWahaConfig ? 'Gerenciar QR Code' : 'Conectar por QR Code'}
          </button>
        </article>
      </div>
    </section>
  );

  const renderWahaForm = () => (
    <div className="grid gap-5 xl:grid-cols-[minmax(0,1fr)_360px]">
      <section className={`rounded-2xl border p-4 sm:p-5 ${panelClass}`}>
        <div className="mb-5 flex items-start gap-3">
          <button
            type="button"
            onClick={handleCloseProviderSetup}
            className={agentiveIconButtonClass(isDark, 'neutral')}
            aria-label="Voltar para seleção de WhatsApp"
          >
            <ArrowLeft className="h-5 w-5" />
          </button>
          <div className="min-w-0">
            <div className={`mb-1 text-[10px] font-semibold uppercase ${subtleClass}`}>
              Novo WhatsApp
            </div>
            <h2 className="text-xl font-semibold">Configurar WhatsApp</h2>
            <p className={`mt-1 text-sm ${mutedClass}`}>A Agentive prepara automaticamente uma conexão exclusiva para sua empresa.</p>
          </div>
        </div>

        <form onSubmit={handleConnectWaha} className="space-y-5">
          <div>
            <div className={`rounded-2xl border p-4 ${softPanelClass}`}>
              <QrCode className={`mb-3 h-5 w-5 ${mutedClass}`} />
              <p className="text-sm font-semibold">QR Code automático</p>
              <p className={`mt-1 text-xs leading-relaxed ${mutedClass}`}>
                A conexão é autenticada exclusivamente ao escanear o QR Code no WhatsApp.
              </p>
            </div>
          </div>

          <button
            type="submit"
            disabled={isLoading}
            className={agentivePrimaryButtonClass('w-full px-5 py-3 font-semibold')}
          >
            <Wifi className="h-4 w-4" />
            {isLoading ? 'Configurando WhatsApp...' : 'Criar conexão WhatsApp'}
          </button>
        </form>
      </section>

      {renderOperationPanel()}
    </div>
  );

  const renderMetaCloudForm = () => {
    const cloudAvailable = Boolean(
      cloudBootstrap?.available
      && cloudBootstrap.app_id
      && cloudBootstrap.configuration_id,
    );

    return (
      <div className="grid gap-5 xl:grid-cols-[minmax(0,1fr)_360px]">
        <section className={`rounded-2xl border p-4 sm:p-5 ${panelClass}`}>
          <div className="mb-5 flex items-start gap-3">
            <button
              type="button"
              onClick={handleCloseProviderSetup}
              className={agentiveIconButtonClass(isDark, 'neutral')}
              aria-label="Voltar para seleção de conexão"
            >
              <ArrowLeft className="h-5 w-5" />
            </button>
            <div className="min-w-0">
              <div className={`mb-1 text-[10px] font-semibold uppercase ${subtleClass}`}>
                Cadastro oficial
              </div>
              <h2 className="text-xl font-semibold">API Oficial da Meta</h2>
              <p className={`mt-1 text-sm leading-relaxed ${mutedClass}`}>
                Autorize sua empresa e escolha o número no ambiente seguro da Meta.
              </p>
            </div>
          </div>

          {isCloudBootstrapLoading ? (
            <div className={`flex min-h-48 items-center justify-center rounded-2xl border p-6 ${softPanelClass}`}>
              <div className="text-center">
                <Loader2 className="mx-auto h-7 w-7 animate-spin text-brand" />
                <p className={`mt-3 text-sm font-semibold ${mutedClass}`}>Preparando cadastro oficial...</p>
              </div>
            </div>
          ) : !cloudAvailable ? (
            <div className={`rounded-2xl border p-4 ${isDark ? 'border-amber-400/20 bg-amber-400/10' : 'border-amber-200 bg-amber-50'}`}>
              <div className="flex items-start gap-3">
                <AlertCircle className={`mt-0.5 h-5 w-5 shrink-0 ${isDark ? 'text-amber-200' : 'text-amber-700'}`} />
                <div>
                  <p className={`text-sm font-semibold ${isDark ? 'text-amber-100' : 'text-amber-800'}`}>
                    Cadastro oficial indisponível
                  </p>
                  <p className={`mt-1 text-sm leading-relaxed ${isDark ? 'text-amber-100/70' : 'text-amber-700/80'}`}>
                    {describeMissingCloudConfiguration(cloudBootstrap?.missing_configuration || [])}
                    {' '}A conexão existente por QR Code não foi alterada.
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => {
                  if (hasWahaConfig) {
                    handleManageProvider('waha');
                  } else {
                    handleSelectWaha();
                  }
                }}
                className={agentiveSecondaryButtonClass(isDark, 'mt-4 w-full px-4 py-2.5 font-semibold sm:w-auto')}
              >
                <QrCode className="h-4 w-4" />
                {hasWahaConfig ? 'Gerenciar conexão por QR Code' : 'Usar conexão por QR Code'}
              </button>
            </div>
          ) : (
            <form onSubmit={handleConnectMetaCloud} className="space-y-5">
              <div className="grid gap-3 md:grid-cols-2">
                <div className={`rounded-2xl border p-4 ${softPanelClass}`}>
                  <Building2 className={`mb-3 h-5 w-5 ${mutedClass}`} />
                  <p className="text-sm font-semibold">Cadastro da empresa</p>
                  <p className={`mt-1 text-xs leading-relaxed ${mutedClass}`}>
                    A Meta solicitará a empresa, a conta do WhatsApp e o número autorizado.
                  </p>
                </div>
                <div className={`rounded-2xl border p-4 ${softPanelClass}`}>
                  <BadgeCheck className={`mb-3 h-5 w-5 ${mutedClass}`} />
                  <p className="text-sm font-semibold">Sem QR Code</p>
                  <p className={`mt-1 text-xs leading-relaxed ${mutedClass}`}>
                    O acesso é validado pela API Oficial e pode usar coexistência quando disponível.
                  </p>
                </div>
              </div>

              <fieldset>
                <legend className="mb-2 text-sm font-semibold">Como este número é usado hoje?</legend>
                <div className="grid gap-2 sm:grid-cols-2" role="radiogroup" aria-label="Tipo de cadastro na Meta">
                  <button
                    type="button"
                    role="radio"
                    aria-checked={cloudSignupMode === 'new_number'}
                    onClick={() => setCloudSignupMode('new_number')}
                    className={`min-h-20 rounded-2xl border p-3 text-left transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/30 ${cloudSignupMode === 'new_number'
                      ? isDark ? 'border-white/25 bg-white/10' : 'border-brand/25 bg-white shadow-flat'
                      : softPanelClass
                      }`}
                  >
                    <span className="text-sm font-semibold">Novo número na API</span>
                    <span className={`mt-1 block text-xs leading-relaxed ${mutedClass}`}>Ainda não usa o WhatsApp Business App.</span>
                  </button>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={cloudSignupMode === 'coexistence'}
                    onClick={() => setCloudSignupMode('coexistence')}
                    className={`min-h-20 rounded-2xl border p-3 text-left transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand/30 ${cloudSignupMode === 'coexistence'
                      ? isDark ? 'border-white/25 bg-white/10' : 'border-brand/25 bg-white shadow-flat'
                      : softPanelClass
                      }`}
                  >
                    <span className="text-sm font-semibold">Já usa WhatsApp Business</span>
                    <span className={`mt-1 block text-xs leading-relaxed ${mutedClass}`}>Mantém o app e conecta pela coexistência.</span>
                  </button>
                </div>
              </fieldset>

              <div className={`rounded-2xl border p-4 ${softPanelClass}`}>
                <div className="flex items-start gap-3">
                  <ShieldCheck className={`mt-0.5 h-5 w-5 shrink-0 ${mutedClass}`} />
                  <p className={`text-xs leading-relaxed ${mutedClass}`}>
                    A autorização abre em uma janela da Meta. O cadastro técnico é concluído automaticamente e a Agentive não salva credenciais no navegador.
                  </p>
                </div>
              </div>

              <button
                type="submit"
                disabled={isLoading}
                className={agentivePrimaryButtonClass('w-full px-5 py-3 font-semibold')}
              >
                <Cloud className="h-4 w-4" />
                {isLoading ? 'Conectando com a Meta...' : 'Continuar com a Meta'}
              </button>
            </form>
          )}
        </section>

        {renderOperationPanel()}
      </div>
    );
  };

  const renderQrPanel = () => (
    <section className={currentProvider === 'zapi' ? agentivePanelClass(isDark, 'p-4 sm:p-5') : `rounded-2xl border p-4 sm:p-5 ${panelClass}`}>
      <div className="mb-5 flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex min-w-0 items-start gap-3">
          <div className={`grid h-11 w-11 shrink-0 place-items-center rounded-xl ${isDark ? 'bg-white/10 text-white' : 'bg-brand text-white'}`}>
            <QrCode className="h-5 w-5" />
          </div>
          <div className="min-w-0">
            <div className={`mb-1 text-[10px] font-semibold uppercase ${subtleClass}`}>
              Pareamento
            </div>
            <h2 className="text-xl font-semibold">QR Code WhatsApp</h2>
            <p className={`mt-1 text-sm ${mutedClass}`}>{qrInstruction}</p>
          </div>
        </div>
        <span className={`inline-flex w-fit items-center gap-1 rounded-full px-2.5 py-1 text-xs font-semibold ring-1 ring-inset ${statusBadgeClass}`}>
          <span className={`h-2 w-2 rounded-full ${statusDotClass}`} />
          {qrcodeBase64 ? 'Pronto para escanear' : error ? 'Erro no QR' : `Tentativa ${qrAttempts}/${currentProvider === 'waha' ? 10 : 3}`}
        </span>
      </div>

      <div className="grid gap-5 lg:grid-cols-[minmax(260px,360px)_minmax(0,1fr)] lg:items-center">
        <div className="flex justify-center lg:justify-start">
          <div className={`flex aspect-square w-full max-w-[300px] items-center justify-center rounded-[24px] border p-3 sm:max-w-[320px] sm:p-5 ${error
            ? isDark ? 'border-red-400/20 bg-red-400/10' : 'border-red-200 bg-red-50'
            : softPanelClass
            }`}
          >
            {qrcodeBase64 ? (
              <img src={qrcodeBase64} alt="QR Code do WhatsApp" className="h-auto w-full max-w-[240px] rounded-xl bg-white sm:max-w-[264px]" />
            ) : error ? (
              <div className="text-center">
                <AlertCircle className={`mx-auto h-10 w-10 ${isDark ? 'text-red-300' : 'text-red-600'}`} />
                <p className={`mt-3 text-sm font-semibold ${isDark ? 'text-red-200' : 'text-red-700'}`}>QR indisponível</p>
              </div>
            ) : (
              <div className="text-center">
                <Loader2 className="mx-auto h-9 w-9 animate-spin text-brand" />
                <p className={`mt-3 text-sm font-semibold ${mutedClass}`}>Gerando QR Code</p>
              </div>
            )}
          </div>
        </div>

        <div className="space-y-3">
          <div className={`rounded-2xl border p-4 ${softPanelClass}`}>
            <p className="text-sm font-semibold">{qrcodeBase64 ? 'Escaneie agora' : error ? 'Aguardando nova tentativa' : 'Preparando conexão'}</p>
            <p className={`mt-1 text-sm leading-relaxed ${mutedClass}`}>
              {qrcodeBase64
                ? qrInstruction
                : error
                  ? 'Tente atualizar o QR Code ou resetar a conexão se o estado persistir.'
                  : currentProvider === 'waha'
                    ? `Aguardando QR Code deste WhatsApp... tentativa ${qrAttempts}/10.`
                    : 'Gerando QR Code deste WhatsApp.'}
            </p>
          </div>

          {qrAttempts >= 10 && !qrcodeBase64 && (
            <button
              type="button"
              onClick={handleManualRetry}
              className={agentiveSecondaryButtonClass(isDark, 'w-full px-4 py-2.5 font-semibold')}
            >
              <RefreshCcw className="h-4 w-4" />
              Tentar novamente
            </button>
          )}

        </div>
      </div>
    </section>
  );

  const renderCloudConnectionPanel = () => {
    const webhookStatusLabel = cloudConnection?.webhook_subscription_status === 'subscribed'
      ? 'Webhook confirmado'
      : cloudConnection?.webhook_subscription_status === 'pending'
        ? 'Webhook pendente'
        : cloudConnection?.webhook_subscription_status === 'error'
          ? 'Webhook com erro'
          : 'Webhook não configurado';
    const cloudProfilePictureUrl = cloudConnection?.profile_picture_url?.trim() || '';
    const showCloudProfilePicture = Boolean(
      cloudProfilePictureUrl && !cloudProfilePictureFailed,
    );

    return (
      <section className={`rounded-2xl border p-4 sm:p-5 ${panelClass}`}>
        <div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_320px] lg:items-start">
          <div className="min-w-0">
            <div className="flex min-w-0 items-start gap-4">
              <div className={`relative grid h-16 w-16 shrink-0 place-items-center overflow-hidden rounded-2xl ${isDark ? 'bg-white/10 text-white' : 'bg-brand text-white'}`}>
                <Cloud className="h-7 w-7" aria-hidden="true" />
                {showCloudProfilePicture && (
                  <img
                    src={cloudProfilePictureUrl}
                    alt={`Foto de perfil de ${cloudConnection?.verified_name || 'WhatsApp'}`}
                    className="absolute inset-0 h-full w-full object-cover"
                    referrerPolicy="no-referrer"
                    onError={() => setCloudProfilePictureFailed(true)}
                  />
                )}
              </div>
              <div className="min-w-0">
                <div className={`mb-1 text-[10px] font-semibold uppercase ${subtleClass}`}>
                  API Oficial da Meta
                </div>
                <h2 className="truncate text-2xl font-semibold">
                  {cloudConnection?.verified_name || 'Nome em validação'}
                </h2>
                <div className={`mt-2 flex flex-wrap gap-2 text-xs ${mutedClass}`}>
                  <span className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-1 ${softPanelClass}`}>
                    <Phone className="h-3.5 w-3.5" />
                    {cloudConnection?.display_phone_number || 'Número em validação'}
                  </span>
                  <span className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-1 ${softPanelClass}`}>
                    <BadgeCheck className="h-3.5 w-3.5" />
                    {cloudConnection?.coexistence ? 'Coexistência ativa' : 'Somente API Oficial'}
                  </span>
                </div>
              </div>
            </div>

            <div className="mt-5 grid gap-3 sm:grid-cols-3">
              <div className={`rounded-2xl border p-3 ${softPanelClass}`}>
                <p className={`text-[10px] font-semibold uppercase ${subtleClass}`}>Nome verificado</p>
                <p className="mt-1 truncate text-sm font-semibold">{cloudConnection?.verified_name || 'Pendente'}</p>
              </div>
              <div className={`rounded-2xl border p-3 ${softPanelClass}`}>
                <p className={`text-[10px] font-semibold uppercase ${subtleClass}`}>Número</p>
                <p className="mt-1 truncate text-sm font-semibold">{cloudConnection?.display_phone_number || 'Pendente'}</p>
              </div>
              <div className={`rounded-2xl border p-3 ${softPanelClass}`}>
                <p className={`text-[10px] font-semibold uppercase ${subtleClass}`}>Recebimento</p>
                <p className="mt-1 truncate text-sm font-semibold">{webhookStatusLabel}</p>
              </div>
            </div>
          </div>

          <div className={`rounded-2xl border p-4 ${isConnected
            ? isDark ? 'border-emerald-400/20 bg-emerald-400/10' : 'border-emerald-200 bg-emerald-50'
            : statusCopy.tone === 'danger'
              ? isDark ? 'border-red-400/20 bg-red-400/10' : 'border-red-200 bg-red-50'
              : isDark ? 'border-amber-400/20 bg-amber-400/10' : 'border-amber-200 bg-amber-50'
            }`}>
            <div className="flex items-start gap-3">
              {isConnected
                ? <CheckCircle2 className={`h-8 w-8 shrink-0 ${isDark ? 'text-emerald-200' : 'text-emerald-700'}`} />
                : <AlertCircle className={`h-8 w-8 shrink-0 ${statusCopy.tone === 'danger'
                  ? isDark ? 'text-red-200' : 'text-red-700'
                  : isDark ? 'text-amber-200' : 'text-amber-700'
                  }`} />}
              <div className="min-w-0">
                <p className="text-sm font-semibold">{statusLabel}</p>
                <p className={`mt-1 text-xs leading-relaxed ${isDark ? 'text-white/65' : 'text-brand/65'}`}>
                  {stateLabel}
                </p>
              </div>
            </div>
          </div>
        </div>
      </section>
    );
  };

  const renderConnectedPanel = () => (
    <section className={`rounded-2xl border p-4 sm:p-5 ${panelClass}`}>
      <div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_320px] lg:items-center">
        <div className="flex min-w-0 items-start gap-4">
          {deviceData?.imgUrl ? (
            <img
              src={deviceData.imgUrl}
              alt="Perfil"
              className="h-16 w-16 shrink-0 rounded-2xl border border-brand/10 object-cover shadow-[0_12px_30px_rgba(2,3,35,0.12)]"
            />
          ) : (
            <div className={`grid h-16 w-16 shrink-0 place-items-center rounded-2xl ${isDark ? 'bg-white/10 text-white' : 'bg-brand text-white'}`}>
              <Smartphone className="h-7 w-7" />
            </div>
          )}
          <div className="min-w-0">
            <div className={`mb-1 text-[10px] font-semibold uppercase ${subtleClass}`}>
              Canal ativo
            </div>
            <h2 className="truncate text-2xl font-semibold">{deviceData?.name || 'Dispositivo conectado'}</h2>
            <div className={`mt-2 flex flex-wrap gap-2 text-xs ${mutedClass}`}>
              <span className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-1 ${softPanelClass}`}>
                <Smartphone className="h-3.5 w-3.5" />
                {deviceData?.phone || 'Telefone sincronizado'}
              </span>
              <span className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-1 ${softPanelClass}`}>
                <Wifi className="h-3.5 w-3.5" />
                {deviceData?.device?.device_model || 'WhatsApp'}
              </span>
            </div>
          </div>
        </div>

        <div className={`rounded-2xl border p-4 ${isDark ? 'border-emerald-400/20 bg-emerald-400/10' : 'border-emerald-200 bg-emerald-50'}`}>
          <div className="flex items-center gap-3">
            <CheckCircle2 className={`h-8 w-8 ${isDark ? 'text-emerald-200' : 'text-emerald-700'}`} />
            <div>
              <p className={`text-sm font-semibold ${isDark ? 'text-emerald-100' : 'text-emerald-800'}`}>Conexão pronta</p>
              <p className={`mt-1 text-xs leading-relaxed ${isDark ? 'text-emerald-100/70' : 'text-emerald-700/70'}`}>
                O canal está disponível para conversas e automações.
              </p>
            </div>
          </div>
        </div>
      </div>
    </section>
  );

  return (
    <div className={`flex min-h-screen w-full justify-center px-3 pb-[calc(8.5rem+env(safe-area-inset-bottom))] pt-3 sm:px-6 sm:pb-28 sm:pt-4 lg:px-8 xl:px-10 2xl:px-12 ${pageClass}`}>
      <div className="w-full max-w-screen-2xl space-y-5">
        <WhatsAppSectionNav />

        <header className={`rounded-2xl border p-4 sm:p-5 ${panelClass}`}>
          <div className="grid gap-5 xl:grid-cols-[minmax(260px,1fr)_minmax(360px,520px)] xl:items-end">
            <div>
              <div className={`mb-2 text-[10px] font-semibold uppercase ${subtleClass}`}>
                Conexões
              </div>
              <div className="flex flex-wrap items-center gap-3">
                <h1 className="text-2xl font-semibold sm:text-3xl">WhatsApp</h1>
                <span className={`inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-xs font-semibold ring-1 ring-inset ${globalStatusBadgeClass}`}>
                  <span className={`h-2 w-2 rounded-full ${globalStatusDotClass}`} />
                  {globalStatusCopy.label}
                </span>
                <span className={`inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-xs font-semibold ring-1 ring-inset ${isDark ? 'bg-white/10 text-white/70 ring-white/10' : 'bg-brand-canvas text-brand/60 ring-brand/10'}`}>
                  {providerLabel}
                </span>
              </div>
              <p className={`mt-2 max-w-3xl text-sm leading-relaxed ${mutedClass}`}>
                Conecte e monitore a API Oficial da Meta e o WhatsApp por QR Code, juntos ou separadamente.
              </p>
            </div>

            <div className="grid gap-2 sm:grid-cols-3">
              {summaryCards.map(({ label, value, helper, icon: Icon }) => (
                <div key={label} className={`min-w-0 rounded-2xl border p-3 ${softPanelClass}`}>
                  <div className="mb-2 flex items-center justify-between gap-2">
                    <span className={`truncate text-[10px] font-semibold uppercase ${subtleClass}`}>{label}</span>
                    <Icon className={`h-4 w-4 shrink-0 ${mutedClass}`} />
                  </div>
                  <p className="truncate text-sm font-semibold">{value}</p>
                  <p className={`mt-1 truncate text-xs ${mutedClass}`}>{helper}</p>
                </div>
              ))}
            </div>
          </div>
        </header>

        {/* Alert Messages */}
        {message && (
          <AgentiveAlert variant="success" title="Status atualizado" onClose={() => setMessage('')}>
            {message}
          </AgentiveAlert>
        )}

        {error && (
          <AgentiveAlert variant="error" title="Não foi possível concluir a ação" onClose={() => setError('')}>
            {error}
          </AgentiveAlert>
        )}

        {renderProviderOverview()}

        {selectedProvider === 'waha' && renderWahaForm()}

        {selectedProvider === 'meta_cloud' && renderMetaCloudForm()}

        {!selectedProvider && currentProvider && (
          <div className="grid gap-5 xl:grid-cols-[minmax(0,1fr)_360px]">
            <div className="space-y-5">
              {isCloudProvider
                ? renderCloudConnectionPanel()
                : isConnected
                  ? renderConnectedPanel()
                  : renderQrPanel()}

              {webhookUrl && currentProvider === 'zapi' && (
                <section className={agentivePanelClass(isDark, 'p-4 sm:p-5')}>
                  <div className="mb-3 flex items-center gap-2">
                    <ShieldCheck className={`h-4 w-4 ${mutedClass}`} />
                    <h3 className="text-base font-semibold">URL do Webhook</h3>
                  </div>
                  <div className={`rounded-2xl border p-4 ${softPanelClass}`}>
                    <p className={`break-all font-mono text-sm ${isDark ? 'text-white/75' : 'text-brand/75'}`}>
                      {webhookUrl}
                    </p>
                  </div>
                </section>
              )}
            </div>

            {renderOperationPanel()}
          </div>
        )}

        <ConfirmDeleteModal
          isOpen={showDisconnectModal}
          onClose={() => {
            setShowDisconnectModal(false);
            setDisconnectProvider(null);
          }}
          onConfirm={handleDisconnect}
          title={(disconnectProvider || currentProvider) === 'meta_cloud' ? 'Desconectar API Oficial?' : 'Desconectar WhatsApp?'}
          message={(disconnectProvider || currentProvider) === 'meta_cloud'
            ? `A Agentive deixará de usar ${cloudConnection?.display_phone_number || cloudConnection?.verified_name || 'este WhatsApp oficial'}. A conexão por QR Code não será alterada.`
            : (disconnectProvider || currentProvider) === 'waha'
              ? `A conexão de ${deviceData?.phone || deviceData?.name || 'este WhatsApp'} será fechada. A API Oficial da Meta não será alterada.`
              : 'A conexão será fechada e será necessário escanear o QR Code novamente.'}
          confirmText={(disconnectProvider || currentProvider) === 'meta_cloud' ? 'Desconectar da Agentive' : 'Desconectar este WhatsApp'}
          variant="warning"
        />

        <ConfirmDeleteModal
          isOpen={showResetModal}
          onClose={() => setShowResetModal(false)}
          onConfirm={handleResetConfig}
          title="Resetar conexão?"
          message={currentProvider === 'waha'
            ? `A conexão de ${activeWhatsAppLabel} será removida e será necessário configurar este WhatsApp novamente.`
            : 'A configuração deste WhatsApp será removida e será necessário configurar tudo novamente.'}
          confirmText="Resetar este WhatsApp"
        />

        {/* Loading Overlay */}
        {isLoading && (
          <div className="fixed inset-0 z-50 flex items-center justify-center bg-brand/45 backdrop-blur-sm">
            <div className={`flex items-center rounded-2xl border p-6 shadow-2xl ${isDark ? 'border-white/10 bg-brand' : 'border-brand/10 bg-white'
              }`}>
              <Loader2 className="mr-4 h-7 w-7 animate-spin text-brand" />
              <p className={`text-lg font-semibold ${isDark ? 'text-white' : 'text-brand'}`}>
                Processando...
              </p>
            </div>
          </div>
        )}
      </div>
    </div>
  );
};

export default WhatsAppConnectPage;
