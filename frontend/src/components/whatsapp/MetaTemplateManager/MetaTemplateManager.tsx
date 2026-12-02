import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertCircle,
  Braces,
  CheckCircle2,
  Clock3,
  ExternalLink,
  FileText,
  Image as ImageIcon,
  Loader2,
  MessageCircleReply,
  MousePointerClick,
  Phone,
  Plus,
  RefreshCw,
  Search,
  UploadCloud,
  Video,
  X,
  XCircle,
} from 'lucide-react';
import {
  createWhatsAppTemplate,
  getWhatsAppTemplates,
  uploadWhatsAppTemplateMedia,
  type CreateWhatsAppTemplatePayload,
  type WhatsAppTemplate,
  type WhatsAppTemplateCategory,
  type WhatsAppTemplateHeaderFormat,
  type WhatsAppTemplateParameterFormat,
  type WhatsAppTemplateParameters,
} from '../../../services/api.ts';
import { useTheme } from '../../../contexts/ThemeContext.tsx';
import {
  getTemplateBody,
  getTemplateButtons,
  getTemplateHeaderFormat,
  getTemplateVariables,
  renderTemplateButtonUrl,
  templateCategoryLabel,
} from '../../../utils/whatsappTemplates.ts';
import { AgentiveAlert } from '../../AgentiveUI.tsx';
import TemplateButtonsEditor, {
  serializeTemplateButtons,
  validateTemplateButtons,
  type TemplateButtonDraft,
} from './TemplateButtonsEditor.tsx';
import styles from './MetaTemplateManager.module.css';

type TemplateStatusFilter = 'ALL' | 'APPROVED' | 'PENDING' | 'REJECTED';
type MediaHeaderFormat = Extract<WhatsAppTemplateHeaderFormat, 'IMAGE' | 'VIDEO' | 'DOCUMENT'>;

interface TemplateFormState {
  name: string;
  category: WhatsAppTemplateCategory;
  language: string;
  parameterFormat: WhatsAppTemplateParameterFormat;
  body: string;
  headerFormat: WhatsAppTemplateHeaderFormat;
  headerText: string;
  footer: string;
}

interface MediaRules {
  accept: string;
  label: string;
  helper: string;
  maxBytes: number;
}

const INITIAL_FORM: TemplateFormState = {
  name: '',
  category: 'UTILITY',
  language: 'pt_BR',
  parameterFormat: 'POSITIONAL',
  body: '',
  headerFormat: 'NONE',
  headerText: '',
  footer: '',
};

const VARIABLE_PATTERN = /\{\{\s*([^{}]+?)\s*\}\}/g;
const TEMPLATE_NAME_PATTERN = /^[a-z][a-z0-9_]*$/;
const TEMPLATE_LANGUAGE_PATTERN = /^[a-z]{2,3}(?:_[A-Z]{2})?$/;
const NAMED_VARIABLE_PATTERN = /^[a-z][a-z0-9_]*$/;
const POSITIONAL_VARIABLE_PATTERN = /^[1-9]\d*$/;

const MEDIA_RULES: Record<MediaHeaderFormat, MediaRules> = {
  IMAGE: {
    accept: 'image/jpeg,image/png',
    label: 'Imagem de exemplo',
    helper: 'JPG ou PNG, até 5 MB.',
    maxBytes: 5 * 1024 * 1024,
  },
  VIDEO: {
    accept: 'video/mp4',
    label: 'Vídeo de exemplo',
    helper: 'MP4, até 16 MB.',
    maxBytes: 16 * 1024 * 1024,
  },
  DOCUMENT: {
    accept: '.pdf,application/pdf',
    label: 'Documento de exemplo',
    helper: 'PDF, até 49 MiB.',
    maxBytes: 49 * 1024 * 1024,
  },
};

const STATUS_FILTERS: Array<{ value: TemplateStatusFilter; label: string }> = [
  { value: 'ALL', label: 'Todos' },
  { value: 'APPROVED', label: 'Aprovados' },
  { value: 'PENDING', label: 'Em análise' },
  { value: 'REJECTED', label: 'Rejeitados' },
];

const normalizeTemplateName = (value: string) => value
  .toLowerCase()
  .replace(/\s+/g, '_')
  .replace(/[^a-z0-9_]/g, '')
  .replace(/_+/g, '_')
  .replace(/^[^a-z]+/, '');

const getApiErrorMessage = (error: unknown, fallback: string): string => {
  const candidate = error as {
    message?: unknown;
    response?: { status?: number; data?: { detail?: unknown } };
  };
  if (candidate?.response?.status === 403) {
    return 'Apenas proprietários, administradores e gerentes podem gerenciar os templates da Meta.';
  }
  const detail = candidate?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (Array.isArray(detail)) {
    const descriptions = detail
      .map((item) => (typeof item === 'object' && item !== null && 'msg' in item ? String(item.msg) : ''))
      .filter(Boolean);
    if (descriptions.length > 0) return descriptions.join(' ');
  }
  if (typeof candidate?.message === 'string' && candidate.message.trim()) return candidate.message;
  return fallback;
};

const extractVariables = (
  text: string,
  parameterFormat: WhatsAppTemplateParameterFormat,
): string[] => {
  const variables: string[] = [];
  for (const match of text.matchAll(VARIABLE_PATTERN)) {
    const variable = String(match[1] || '').trim();
    if (variable && !variables.includes(variable)) variables.push(variable);
  }
  if (parameterFormat === 'POSITIONAL') {
    return variables.sort((left, right) => Number(left) - Number(right));
  }
  return variables;
};

const validateVariables = (
  variables: string[],
  parameterFormat: WhatsAppTemplateParameterFormat,
  fieldLabel: string,
): string | null => {
  if (parameterFormat === 'NAMED') {
    const invalid = variables.find((variable) => !NAMED_VARIABLE_PATTERN.test(variable));
    return invalid
      ? `${fieldLabel}: use nomes em minúsculas, como {{nome_cliente}}.`
      : null;
  }

  const invalid = variables.find((variable) => !POSITIONAL_VARIABLE_PATTERN.test(variable));
  if (invalid) return `${fieldLabel}: use variáveis numeradas, como {{1}} e {{2}}.`;

  const positions = variables.map(Number).sort((left, right) => left - right);
  const hasGap = positions.some((position, index) => position !== index + 1);
  return hasGap ? `${fieldLabel}: numere as variáveis em sequência, começando por {{1}}.` : null;
};

const buildExamples = (
  variables: string[],
  values: Record<string, string>,
  parameterFormat: WhatsAppTemplateParameterFormat,
): WhatsAppTemplateParameters => parameterFormat === 'NAMED'
  ? Object.fromEntries(variables.map((variable) => [variable, values[variable].trim()]))
  : variables.map((variable) => values[variable].trim());

const hasMalformedVariableBraces = (text: string): boolean => {
  const residual = text.replace(VARIABLE_PATTERN, '');
  return residual.includes('{{') || residual.includes('}}');
};

const statusMeta = (rawStatus: string) => {
  const status = String(rawStatus || 'UNKNOWN').trim().toUpperCase();
  if (status === 'APPROVED') {
    return { label: 'Aprovado', tone: 'success' as const, icon: CheckCircle2 };
  }
  if (status === 'PENDING' || status === 'IN_REVIEW') {
    return { label: 'Em análise', tone: 'warning' as const, icon: Clock3 };
  }
  if (status === 'REJECTED') {
    return { label: 'Rejeitado', tone: 'danger' as const, icon: XCircle };
  }
  const label = status
    .toLowerCase()
    .split('_')
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ') || 'Status desconhecido';
  return { label, tone: 'neutral' as const, icon: AlertCircle };
};

const mediaFileIsValid = (file: File, format: MediaHeaderFormat): boolean => {
  const mimeType = file.type.toLowerCase();
  const extension = file.name.includes('.') ? `.${file.name.split('.').pop()?.toLowerCase()}` : '';
  if (format === 'IMAGE') {
    return (mimeType === 'image/jpeg' && ['.jpg', '.jpeg'].includes(extension))
      || (mimeType === 'image/png' && extension === '.png');
  }
  if (format === 'VIDEO') return mimeType === 'video/mp4' && extension === '.mp4';
  return mimeType === 'application/pdf' && extension === '.pdf';
};

const MetaTemplateManager: React.FC = () => {
  const { isDark } = useTheme();
  const [templates, setTemplates] = useState<WhatsAppTemplate[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [canManageTemplates, setCanManageTemplates] = useState<boolean | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState<TemplateStatusFilter>('ALL');
  const [isModalOpen, setIsModalOpen] = useState(false);
  const [form, setForm] = useState<TemplateFormState>(INITIAL_FORM);
  const [bodyExamples, setBodyExamples] = useState<Record<string, string>>({});
  const [headerExamples, setHeaderExamples] = useState<Record<string, string>>({});
  const [mediaFile, setMediaFile] = useState<File | null>(null);
  const [buttons, setButtons] = useState<TemplateButtonDraft[]>([]);
  const [showButtonErrors, setShowButtonErrors] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);

  const loadTemplates = useCallback(async () => {
    setIsLoading(true);
    setCanManageTemplates(null);
    setLoadError(null);
    try {
      const nextTemplates = await getWhatsAppTemplates({ status: 'ALL' });
      setTemplates(nextTemplates);
      setCanManageTemplates(true);
    } catch (error) {
      const responseStatus = (error as { response?: { status?: number } })?.response?.status;
      setCanManageTemplates(responseStatus === 403 ? false : null);
      setLoadError(getApiErrorMessage(error, 'Não foi possível carregar os templates desta conta da Meta.'));
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadTemplates();
  }, [loadTemplates]);

  useEffect(() => {
    if (!isModalOpen) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !isSubmitting) setIsModalOpen(false);
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [isModalOpen, isSubmitting]);

  const bodyVariables = useMemo(
    () => extractVariables(form.body, form.parameterFormat),
    [form.body, form.parameterFormat],
  );
  const headerVariables = useMemo(
    () => form.headerFormat === 'TEXT'
      ? extractVariables(form.headerText, form.parameterFormat)
      : [],
    [form.headerFormat, form.headerText, form.parameterFormat],
  );

  const statusCounts = useMemo(() => templates.reduce<Record<TemplateStatusFilter, number>>(
    (counts, template) => {
      counts.ALL += 1;
      const status = template.status.toUpperCase();
      if (status === 'APPROVED') counts.APPROVED += 1;
      if (status === 'PENDING' || status === 'IN_REVIEW') counts.PENDING += 1;
      if (status === 'REJECTED') counts.REJECTED += 1;
      return counts;
    },
    { ALL: 0, APPROVED: 0, PENDING: 0, REJECTED: 0 },
  ), [templates]);

  const visibleTemplates = useMemo(() => {
    const normalizedQuery = query.trim().toLowerCase();
    return templates
      .filter((template) => {
        const normalizedStatus = template.status.toUpperCase();
        if (statusFilter === 'APPROVED' && normalizedStatus !== 'APPROVED') return false;
        if (statusFilter === 'PENDING' && !['PENDING', 'IN_REVIEW'].includes(normalizedStatus)) return false;
        if (statusFilter === 'REJECTED' && normalizedStatus !== 'REJECTED') return false;
        if (!normalizedQuery) return true;
        return [
          template.name,
          template.language,
          template.category,
          getTemplateBody(template),
        ].some((value) => value.toLowerCase().includes(normalizedQuery));
      })
      .sort((left, right) => left.name.localeCompare(right.name, 'pt-BR'));
  }, [query, statusFilter, templates]);

  const updateForm = <Key extends keyof TemplateFormState>(
    key: Key,
    value: TemplateFormState[Key],
  ) => {
    setForm((current) => ({ ...current, [key]: value }));
    setFormError(null);
  };

  const openCreateModal = () => {
    setForm(INITIAL_FORM);
    setBodyExamples({});
    setHeaderExamples({});
    setMediaFile(null);
    setButtons([]);
    setShowButtonErrors(false);
    setFormError(null);
    setIsModalOpen(true);
  };

  const closeCreateModal = () => {
    if (isSubmitting) return;
    setIsModalOpen(false);
  };

  const handleMediaFile = (file: File | null) => {
    setFormError(null);
    if (!file || !['IMAGE', 'VIDEO', 'DOCUMENT'].includes(form.headerFormat)) {
      setMediaFile(null);
      return;
    }
    const format = form.headerFormat as MediaHeaderFormat;
    const rules = MEDIA_RULES[format];
    if (!mediaFileIsValid(file, format)) {
      setMediaFile(null);
      setFormError(`Selecione um arquivo compatível. ${rules.helper}`);
      return;
    }
    if (file.size <= 0) {
      setMediaFile(null);
      setFormError('O arquivo selecionado está vazio.');
      return;
    }
    if (file.size > rules.maxBytes) {
      setMediaFile(null);
      setFormError(`O arquivo excede o limite permitido. ${rules.helper}`);
      return;
    }
    setMediaFile(file);
  };

  const validateForm = (): string | null => {
    if (!form.name || !TEMPLATE_NAME_PATTERN.test(form.name)) {
      return 'O nome deve começar por uma letra minúscula e usar somente letras, números e sublinhado.';
    }
    if (!TEMPLATE_LANGUAGE_PATTERN.test(form.language.trim())) {
      return 'Informe um código de idioma válido, como pt_BR ou es.';
    }
    if (!form.body.trim()) return 'Escreva o corpo da mensagem.';
    if (form.body.length > 1024) return 'O corpo pode ter no máximo 1024 caracteres.';
    if (form.headerText.length > 60) return 'O header pode ter no máximo 60 caracteres.';
    if (form.footer.length > 60) return 'O rodapé pode ter no máximo 60 caracteres.';
    if (hasMalformedVariableBraces(form.body)) return 'Revise as chaves das variáveis no corpo.';
    if (form.footer.includes('{{') || form.footer.includes('}}')) return 'O rodapé não aceita variáveis.';

    const bodyVariableError = validateVariables(bodyVariables, form.parameterFormat, 'Corpo');
    if (bodyVariableError) return bodyVariableError;
    const missingBodyExample = bodyVariables.find((variable) => !bodyExamples[variable]?.trim());
    if (missingBodyExample) return `Preencha um exemplo para a variável {{${missingBodyExample}}} do corpo.`;

    if (form.headerFormat === 'TEXT') {
      if (!form.headerText.trim()) return 'Escreva o texto do header.';
      if (hasMalformedVariableBraces(form.headerText)) return 'Revise as chaves das variáveis no header.';
      if (form.parameterFormat === 'POSITIONAL' && headerVariables.length > 0) {
        return 'Variáveis no header de texto são permitidas nesta tela apenas no formato nomeado.';
      }
      const headerVariableError = validateVariables(headerVariables, form.parameterFormat, 'Header');
      if (headerVariableError) return headerVariableError;
      const missingHeaderExample = headerVariables.find((variable) => !headerExamples[variable]?.trim());
      if (missingHeaderExample) return `Preencha um exemplo para a variável {{${missingHeaderExample}}} do header.`;
    }

    if (['IMAGE', 'VIDEO', 'DOCUMENT'].includes(form.headerFormat) && !mediaFile) {
      return 'Selecione a mídia de exemplo exigida para o header.';
    }
    const buttonValidation = validateTemplateButtons(buttons, form.parameterFormat);
    if (!buttonValidation.isValid) {
      return buttonValidation.generalErrors[0]
        || Object.values(buttonValidation.rowErrors).flat()[0]
        || 'Revise os botões do template.';
    }
    return null;
  };

  const handleCreateTemplate = async (event: React.FormEvent) => {
    event.preventDefault();
    setShowButtonErrors(true);
    const validationError = validateForm();
    if (validationError) {
      setFormError(validationError);
      return;
    }

    setIsSubmitting(true);
    setFormError(null);
    try {
      let mediaHandle: string | undefined;
      if (mediaFile && ['IMAGE', 'VIDEO', 'DOCUMENT'].includes(form.headerFormat)) {
        const upload = await uploadWhatsAppTemplateMedia(mediaFile);
        if (!upload?.handle) throw new Error('A Meta não retornou o identificador da mídia de exemplo.');
        mediaHandle = upload.handle;
      }

      const payload: CreateWhatsAppTemplatePayload = {
        name: form.name,
        category: form.category,
        language: form.language.trim(),
        parameter_format: form.parameterFormat,
        body: {
          text: form.body.trim(),
          examples: buildExamples(bodyVariables, bodyExamples, form.parameterFormat),
        },
        ...(form.footer.trim() ? { footer: form.footer.trim() } : {}),
        ...(buttons.length > 0 ? { buttons: serializeTemplateButtons(buttons) } : {}),
      };

      if (form.headerFormat === 'TEXT') {
        payload.header = {
          format: 'TEXT',
          text: form.headerText.trim(),
          ...(headerVariables.length > 0
            ? { examples: buildExamples(headerVariables, headerExamples, form.parameterFormat) }
            : {}),
        };
      } else if (form.headerFormat !== 'NONE') {
        payload.header = {
          format: form.headerFormat,
          media_handle: mediaHandle,
        };
      }

      const createdTemplate = await createWhatsAppTemplate(payload);
      setSuccessMessage(`Template ${createdTemplate.name || form.name} enviado para análise da Meta.`);
      setIsModalOpen(false);
      await loadTemplates();
    } catch (error) {
      setFormError(getApiErrorMessage(error, 'Não foi possível criar o template na Meta.'));
    } finally {
      setIsSubmitting(false);
    }
  };

  const mediaRules = ['IMAGE', 'VIDEO', 'DOCUMENT'].includes(form.headerFormat)
    ? MEDIA_RULES[form.headerFormat as MediaHeaderFormat]
    : null;
  const previewButtons = serializeTemplateButtons(buttons);

  return (
    <section className={styles.root} data-dark={isDark ? 'true' : 'false'} aria-labelledby="meta-template-manager-title">
      <div className={styles.sectionHeader}>
        <div className={styles.sectionHeading}>
          <div className={styles.sectionIcon}><FileText aria-hidden="true" /></div>
          <div>
            <p className={styles.eyebrow}>API Oficial da Meta</p>
            <h1 id="meta-template-manager-title">Templates</h1>
            <p>Gerencie modelos e acompanhe a aprovação sem sair da Agentive.</p>
          </div>
        </div>
        <div className={styles.headerActions}>
          <button
            type="button"
            className={styles.iconButton}
            onClick={() => void loadTemplates()}
            disabled={isLoading}
            aria-label="Atualizar templates"
            title="Atualizar templates"
          >
            <RefreshCw className={isLoading ? styles.spinning : ''} aria-hidden="true" />
          </button>
          <button
            type="button"
            className={styles.primaryButton}
            onClick={openCreateModal}
            disabled={canManageTemplates !== true}
          >
            <Plus aria-hidden="true" />
            Criar template
          </button>
        </div>
      </div>

      {successMessage && (
        <AgentiveAlert variant="success" title="Template enviado" onClose={() => setSuccessMessage(null)}>
          {successMessage} A aprovação e o status final são definidos pela Meta.
        </AgentiveAlert>
      )}

      <div className={styles.toolbar}>
        <label className={styles.searchField}>
          <Search aria-hidden="true" />
          <span className={styles.srOnly}>Buscar templates</span>
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Buscar por nome, idioma ou conteúdo"
          />
        </label>
        <div className={styles.filters} role="group" aria-label="Filtrar templates por status">
          {STATUS_FILTERS.map((filter) => (
            <button
              key={filter.value}
              type="button"
              className={statusFilter === filter.value ? styles.filterActive : styles.filterButton}
              onClick={() => setStatusFilter(filter.value)}
            >
              {filter.label}
              <span>{statusCounts[filter.value]}</span>
            </button>
          ))}
        </div>
      </div>

      {isLoading && (
        <div className={styles.loadingState} role="status">
          <Loader2 className={styles.spinning} aria-hidden="true" />
          Carregando templates da Meta…
        </div>
      )}

      {!isLoading && loadError && (
        <AgentiveAlert variant="error" title="Templates indisponíveis">
          <p>{loadError}</p>
          <button type="button" className={styles.inlineAction} onClick={() => void loadTemplates()}>
            Tentar novamente
          </button>
        </AgentiveAlert>
      )}

      {!isLoading && !loadError && visibleTemplates.length === 0 && (
        <div className={styles.emptyState}>
          <FileText aria-hidden="true" />
          <p>{templates.length === 0 ? 'Nenhum template foi criado nesta conta.' : 'Nenhum template corresponde ao filtro.'}</p>
          {templates.length === 0 && (
            <button type="button" className={styles.inlineAction} onClick={openCreateModal}>Criar o primeiro template</button>
          )}
        </div>
      )}

      {!isLoading && !loadError && visibleTemplates.length > 0 && (
        <div className={styles.templateList}>
          {visibleTemplates.map((template) => {
            const status = statusMeta(template.status);
            const StatusIcon = status.icon;
            const headerFormat = getTemplateHeaderFormat(template);
            const variables = getTemplateVariables(template);
            const templateButtons = getTemplateButtons(template);
            return (
              <article key={`${template.id || template.name}:${template.language}`} className={styles.templateRow}>
                <div className={styles.templateMain}>
                  <div className={styles.templateTitleLine}>
                    <h3>{template.name}</h3>
                    <span className={styles[`status_${status.tone}`]}>
                      <StatusIcon aria-hidden="true" />
                      {status.label}
                    </span>
                  </div>
                  <p className={styles.templateBody}>{getTemplateBody(template) || 'Template sem prévia de texto.'}</p>
                  {templateButtons.length > 0 && (
                    <div className={styles.templateButtonsSummary} aria-label={`${templateButtons.length} botões no template`}>
                      {templateButtons.slice(0, 3).map((button, index) => (
                        <span key={`${button.type}:${button.text}:${index}`}>{button.text}</span>
                      ))}
                      {templateButtons.length > 3 && <span>+{templateButtons.length - 3}</span>}
                    </div>
                  )}
                  {template.status.toUpperCase() === 'REJECTED' && template.rejected_reason && (
                    <p className={styles.rejectionReason}>Motivo: {template.rejected_reason}</p>
                  )}
                </div>
                <div className={styles.templateMeta}>
                  <span>{templateCategoryLabel(template.category)}</span>
                  <span>{template.language}</span>
                  <span>{template.parameter_format?.toUpperCase() === 'NAMED' ? 'Nomeado' : 'Posicional'}</span>
                  {headerFormat && <span>Header {headerFormat.toLowerCase()}</span>}
                  {variables.length > 0 && <span><Braces aria-hidden="true" /> {variables.length} variáveis</span>}
                  {templateButtons.length > 0 && <span><MousePointerClick aria-hidden="true" /> {templateButtons.length} botões</span>}
                </div>
              </article>
            );
          })}
        </div>
      )}

      <p className={styles.audioNotice}>
        Headers com áudio não são aceitos pela Meta. Nesta tela, mídia de template pode ser imagem, vídeo ou documento.
      </p>

      {isModalOpen && (
        <div className={styles.modalRoot} role="dialog" aria-modal="true" aria-labelledby="create-meta-template-title">
          <button
            type="button"
            className={styles.backdrop}
            onClick={closeCreateModal}
            aria-label="Fechar criação de template"
          />
          <form className={styles.modal} onSubmit={handleCreateTemplate}>
            <header className={styles.modalHeader}>
              <div>
                <p className={styles.eyebrow}>API Oficial da Meta</p>
                <h2 id="create-meta-template-title">Criar template</h2>
                <p>Preencha o conteúdo e os exemplos que serão enviados para análise.</p>
              </div>
              <button type="button" className={styles.iconButton} onClick={closeCreateModal} disabled={isSubmitting} aria-label="Fechar">
                <X aria-hidden="true" />
              </button>
            </header>

            <div className={styles.modalContent}>
              <div className={styles.formGrid}>
                <label className={styles.field}>
                  <span>Nome</span>
                  <input
                    value={form.name}
                    onChange={(event) => updateForm('name', normalizeTemplateName(event.target.value))}
                    placeholder="confirmacao_agendamento"
                    maxLength={512}
                    autoFocus
                    required
                  />
                  <small>Comece por uma letra; use apenas minúsculas, números e sublinhado.</small>
                </label>
                <label className={styles.field}>
                  <span>Idioma</span>
                  <input
                    value={form.language}
                    onChange={(event) => updateForm('language', event.target.value)}
                    placeholder="pt_BR"
                    list="meta-template-languages"
                    maxLength={16}
                    pattern="[a-z]{2,3}(_[A-Z]{2})?"
                    required
                  />
                  <datalist id="meta-template-languages">
                    <option value="pt_BR" />
                    <option value="en_US" />
                    <option value="es" />
                    <option value="es_ES" />
                    <option value="es_AR" />
                  </datalist>
                </label>
                <label className={styles.field}>
                  <span>Categoria</span>
                  <select
                    value={form.category}
                    onChange={(event) => updateForm('category', event.target.value as WhatsAppTemplateCategory)}
                  >
                    <option value="UTILITY">Utilidade</option>
                    <option value="MARKETING">Marketing</option>
                  </select>
                </label>
                <label className={styles.field}>
                  <span>Formato das variáveis</span>
                  <select
                    value={form.parameterFormat}
                    onChange={(event) => {
                      updateForm('parameterFormat', event.target.value as WhatsAppTemplateParameterFormat);
                      setBodyExamples({});
                      setHeaderExamples({});
                    }}
                  >
                    <option value="POSITIONAL">Posicional — {'{{1}}'}</option>
                    <option value="NAMED">Nomeado — {'{{nome}}'}</option>
                  </select>
                </label>
              </div>

              <label className={styles.field}>
                <span>Corpo da mensagem</span>
                <textarea
                  value={form.body}
                  onChange={(event) => updateForm('body', event.target.value)}
                  rows={6}
                  maxLength={1024}
                  placeholder={form.parameterFormat === 'NAMED'
                    ? 'Olá, {{nome}}. Seu atendimento está confirmado.'
                    : 'Olá, {{1}}. Seu atendimento está confirmado.'}
                  required
                />
                <small>{form.body.length}/1024 caracteres · as variáveis são detectadas automaticamente.</small>
              </label>

              {bodyVariables.length > 0 && (
                <div className={styles.examplesPanel}>
                  <div className={styles.examplesHeading}>
                    <Braces aria-hidden="true" />
                    <div>
                      <h3>Exemplos do corpo</h3>
                      <p>Obrigatórios para a Meta analisar o uso de cada variável.</p>
                    </div>
                  </div>
                  <div className={styles.exampleGrid}>
                    {bodyVariables.map((variable, index) => (
                      <label key={`body:${variable}`} className={styles.field}>
                        <span>{form.parameterFormat === 'NAMED' ? variable : `Campo ${index + 1}`} <code>{`{{${variable}}}`}</code></span>
                        <input
                          value={bodyExamples[variable] || ''}
                          onChange={(event) => setBodyExamples((current) => ({ ...current, [variable]: event.target.value }))}
                          placeholder="Exemplo real"
                          maxLength={1024}
                          required
                        />
                      </label>
                    ))}
                  </div>
                </div>
              )}

              <div className={styles.sectionDivider}>
                <div>
                  <h3>Header</h3>
                  <p>Opcional. Áudio não é suportado pela Meta em headers de template.</p>
                </div>
                <label className={styles.compactSelect}>
                  <span className={styles.srOnly}>Tipo do header</span>
                  <select
                    value={form.headerFormat}
                    onChange={(event) => {
                      updateForm('headerFormat', event.target.value as WhatsAppTemplateHeaderFormat);
                      setHeaderExamples({});
                      setMediaFile(null);
                    }}
                  >
                    <option value="NONE">Sem header</option>
                    <option value="TEXT">Texto</option>
                    <option value="IMAGE">Imagem</option>
                    <option value="VIDEO">Vídeo</option>
                    <option value="DOCUMENT">Documento</option>
                  </select>
                </label>
              </div>

              {form.headerFormat === 'TEXT' && (
                <>
                  <label className={styles.field}>
                    <span>Texto do header</span>
                    <input
                      value={form.headerText}
                      onChange={(event) => updateForm('headerText', event.target.value)}
                      placeholder={form.parameterFormat === 'NAMED' ? 'Olá, {{nome}}' : 'Confirmação de atendimento'}
                      maxLength={60}
                      required
                    />
                    {form.parameterFormat === 'POSITIONAL' && (
                      <small>Para evitar ambiguidade entre componentes, use texto fixo ou altere para variáveis nomeadas.</small>
                    )}
                  </label>
                  {headerVariables.length > 0 && form.parameterFormat === 'NAMED' && (
                    <div className={styles.examplesPanel}>
                      <div className={styles.examplesHeading}>
                        <Braces aria-hidden="true" />
                        <div>
                          <h3>Exemplos do header</h3>
                          <p>Os exemplos do header são enviados separadamente dos exemplos do corpo.</p>
                        </div>
                      </div>
                      <div className={styles.exampleGrid}>
                        {headerVariables.map((variable) => (
                          <label key={`header:${variable}`} className={styles.field}>
                            <span>{variable} <code>{`{{${variable}}}`}</code></span>
                            <input
                              value={headerExamples[variable] || ''}
                              onChange={(event) => setHeaderExamples((current) => ({ ...current, [variable]: event.target.value }))}
                              placeholder="Exemplo real"
                              maxLength={1024}
                              required
                            />
                          </label>
                        ))}
                      </div>
                    </div>
                  )}
                </>
              )}

              {mediaRules && (
                <label className={styles.uploadField}>
                  {form.headerFormat === 'IMAGE'
                    ? <ImageIcon aria-hidden="true" />
                    : form.headerFormat === 'VIDEO'
                      ? <Video aria-hidden="true" />
                      : <FileText aria-hidden="true" />}
                  <span className={styles.uploadCopy}>
                    <strong>{mediaFile?.name || mediaRules.label}</strong>
                    <small>{mediaFile ? 'Clique para trocar o arquivo.' : mediaRules.helper}</small>
                  </span>
                  <UploadCloud aria-hidden="true" />
                  <input
                    key={form.headerFormat}
                    type="file"
                    accept={mediaRules.accept}
                    onChange={(event) => handleMediaFile(event.target.files?.[0] || null)}
                    required
                  />
                </label>
              )}

              <label className={styles.field}>
                <span>Rodapé <em>opcional</em></span>
                <input
                  value={form.footer}
                  onChange={(event) => updateForm('footer', event.target.value)}
                  placeholder="Responda SAIR para não receber mais mensagens"
                  maxLength={60}
                />
                <small>{form.footer.length}/60 caracteres.</small>
              </label>

              <TemplateButtonsEditor
                buttons={buttons}
                disabled={isSubmitting}
                onChange={(nextButtons) => {
                  setButtons(nextButtons);
                  setFormError(null);
                }}
                parameterFormat={form.parameterFormat}
                showErrors={showButtonErrors}
              />

              {formError && <AgentiveAlert variant="error">{formError}</AgentiveAlert>}

              <div className={styles.preview}>
                <p className={styles.eyebrow}>Prévia</p>
                {mediaRules && (
                  <div className={styles.previewMedia}>
                    {form.headerFormat === 'IMAGE'
                      ? <ImageIcon aria-hidden="true" />
                      : form.headerFormat === 'VIDEO'
                        ? <Video aria-hidden="true" />
                        : <FileText aria-hidden="true" />}
                    {mediaFile?.name || mediaRules.label}
                  </div>
                )}
                {form.headerFormat === 'TEXT' && form.headerText && <strong>{form.headerText}</strong>}
                <p>{form.body || 'O corpo do template aparecerá aqui.'}</p>
                {form.footer && <small>{form.footer}</small>}
                {previewButtons.length > 0 && (
                  <div className={styles.previewButtons} aria-label="Prévia dos botões">
                    {previewButtons.map((button, index) => {
                      const ButtonIcon = button.type === 'QUICK_REPLY'
                        ? MessageCircleReply
                        : button.type === 'URL'
                          ? ExternalLink
                          : Phone;
                      const destination = button.type === 'URL'
                        ? renderTemplateButtonUrl(button)
                        : button.type === 'PHONE_NUMBER'
                          ? button.phone_number
                          : undefined;
                      return (
                        <div
                          key={`${button.type}:${index}`}
                          className={styles.previewButton}
                          title={destination || undefined}
                        >
                          <ButtonIcon aria-hidden="true" />
                          <span>{button.text || `Botão ${index + 1}`}</span>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            </div>

            <footer className={styles.modalFooter}>
              <p>Novos templates normalmente ficam em análise antes de poderem ser enviados.</p>
              <div>
                <button type="button" className={styles.secondaryButton} onClick={closeCreateModal} disabled={isSubmitting}>
                  Cancelar
                </button>
                <button type="submit" className={styles.primaryButton} disabled={isSubmitting}>
                  {isSubmitting ? <Loader2 className={styles.spinning} aria-hidden="true" /> : <UploadCloud aria-hidden="true" />}
                  {isSubmitting ? (mediaFile ? 'Enviando mídia…' : 'Criando…') : 'Enviar para análise'}
                </button>
              </div>
            </footer>
          </form>
        </div>
      )}
    </section>
  );
};

export default MetaTemplateManager;
