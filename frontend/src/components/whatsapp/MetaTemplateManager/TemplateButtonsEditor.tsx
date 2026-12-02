import React, { useMemo } from 'react';
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  ExternalLink,
  MessageCircleReply,
  Phone,
  Plus,
  Trash2,
} from 'lucide-react';
import type {
  CreateWhatsAppTemplateButton,
  WhatsAppTemplateButtonType,
  WhatsAppTemplateParameterFormat,
} from '../../../services/api.ts';
import styles from './MetaTemplateManager.module.css';

export type TemplateButtonUrlMode = 'STATIC' | 'DYNAMIC';

export interface TemplateButtonDraft {
  id: string;
  type: WhatsAppTemplateButtonType;
  text: string;
  url: string;
  urlMode: TemplateButtonUrlMode;
  urlExample: string;
  phoneNumber: string;
}

export interface TemplateButtonsValidation {
  isValid: boolean;
  generalErrors: string[];
  rowErrors: Record<string, string[]>;
}

interface TemplateButtonsEditorProps {
  buttons: TemplateButtonDraft[];
  disabled?: boolean;
  onChange: (buttons: TemplateButtonDraft[]) => void;
  parameterFormat: WhatsAppTemplateParameterFormat;
  showErrors?: boolean;
}

const MAX_BUTTONS = 10;
const MAX_URL_BUTTONS = 2;
const MAX_PHONE_BUTTONS = 1;
const MAX_BUTTON_TEXT_LENGTH = 25;
const MAX_URL_LENGTH = 2000;
const MAX_URL_EXAMPLE_LENGTH = 1024;
const DYNAMIC_URL_PATTERN = /\{\{\s*([^{}]+?)\s*\}\}\s*$/;
const ANY_VARIABLE_PATTERN = /\{\{\s*[^{}]+?\s*\}\}/g;
const INTERNATIONAL_PHONE_PATTERN = /^\+?[0-9][0-9 ().-]*[0-9]$/;
const NAMED_VARIABLE_PATTERN = /^[a-z][a-z0-9_]{0,79}$/;

let draftSequence = 0;

export const createTemplateButtonDraft = (
  type: WhatsAppTemplateButtonType = 'QUICK_REPLY',
): TemplateButtonDraft => {
  draftSequence += 1;
  return {
    id: `template-button-${Date.now()}-${draftSequence}`,
    type,
    text: '',
    url: '',
    urlMode: 'STATIC',
    urlExample: '',
    phoneNumber: '',
  };
};

const buttonTypeLabel: Record<WhatsAppTemplateButtonType, string> = {
  QUICK_REPLY: 'Resposta rápida',
  URL: 'Abrir site',
  PHONE_NUMBER: 'Ligar',
};

const validHttpsUrl = (value: string): boolean => {
  if (/\s|[\u0000-\u001f\u007f]/.test(value)) return false;
  try {
    const parsed = new URL(value);
    return parsed.protocol === 'https:'
      && Boolean(parsed.hostname)
      && !parsed.username
      && !parsed.password;
  } catch {
    return false;
  }
};

const dynamicVariableIsInPathOrQuery = (value: string): boolean => {
  const variableIndex = value.search(/\{\{/);
  const schemeEnd = value.indexOf('://');
  if (variableIndex < 0 || schemeEnd < 0) return false;
  const authorityStart = schemeEnd + 3;
  const relativePathOrQueryIndex = value.slice(authorityStart).search(/[/?#]/);
  if (relativePathOrQueryIndex < 0) return false;
  return variableIndex >= authorityStart + relativePathOrQueryIndex;
};

const buttonFamily = (type: WhatsAppTemplateButtonType): 'QUICK_REPLY' | 'CALL_TO_ACTION' => (
  type === 'QUICK_REPLY' ? 'QUICK_REPLY' : 'CALL_TO_ACTION'
);

const hasSeparatedButtonFamilies = (buttons: TemplateButtonDraft[]): boolean => {
  const closedFamilies = new Set<'QUICK_REPLY' | 'CALL_TO_ACTION'>();
  let currentFamily: 'QUICK_REPLY' | 'CALL_TO_ACTION' | null = null;
  for (const button of buttons) {
    const family = buttonFamily(button.type);
    if (family === currentFamily) continue;
    if (currentFamily) closedFamilies.add(currentFamily);
    if (closedFamilies.has(family)) return true;
    currentFamily = family;
  }
  return false;
};

export const validateTemplateButtons = (
  buttons: TemplateButtonDraft[],
  parameterFormat: WhatsAppTemplateParameterFormat,
): TemplateButtonsValidation => {
  const generalErrors: string[] = [];
  const rowErrors: Record<string, string[]> = {};
  const urlCount = buttons.filter((button) => button.type === 'URL').length;
  const phoneCount = buttons.filter((button) => button.type === 'PHONE_NUMBER').length;

  if (buttons.length > MAX_BUTTONS) generalErrors.push('Use no máximo 10 botões por template.');
  if (urlCount > MAX_URL_BUTTONS) generalErrors.push('Use no máximo 2 botões de site.');
  if (phoneCount > MAX_PHONE_BUTTONS) generalErrors.push('Use no máximo 1 botão de telefone.');
  if (hasSeparatedButtonFamilies(buttons)) {
    generalErrors.push('Agrupe todas as respostas rápidas; a Meta não aceita essa família intercalada com ações.');
  }

  buttons.forEach((button) => {
    const errors: string[] = [];
    const label = button.text.trim();
    if (!label) errors.push('Informe o texto do botão.');
    if (label.length > MAX_BUTTON_TEXT_LENGTH) errors.push('O texto pode ter no máximo 25 caracteres.');
    if (label.includes('{{') || label.includes('}}')) errors.push('O texto do botão não aceita variáveis.');

    if (button.type === 'URL') {
      const url = button.url.trim();
      const variables = url.match(ANY_VARIABLE_PATTERN) || [];
      if (!url) {
        errors.push('Informe a URL do botão.');
      } else if (url.length > MAX_URL_LENGTH) {
        errors.push('A URL pode ter no máximo 2.000 caracteres.');
      } else if (button.urlMode === 'STATIC') {
        if (variables.length > 0 || url.includes('{{') || url.includes('}}')) {
          errors.push('Links fixos não podem conter variáveis.');
        } else if (!validHttpsUrl(url)) {
          errors.push('Use uma URL HTTPS válida, sem usuário ou senha.');
        }
      } else {
        const expectedVariable = parameterFormat === 'POSITIONAL' ? '1' : null;
        const dynamicMatch = url.match(DYNAMIC_URL_PATTERN);
        const dynamicVariable = dynamicMatch?.[1]?.trim() || '';
        const variableIsValid = parameterFormat === 'POSITIONAL'
          ? dynamicVariable === expectedVariable
          : NAMED_VARIABLE_PATTERN.test(dynamicVariable);
        if (variables.length !== 1 || !dynamicMatch || !variableIsValid) {
          errors.push(parameterFormat === 'POSITIONAL'
            ? 'O link dinâmico deve terminar com uma única variável {{1}}.'
            : 'O link dinâmico deve terminar com uma variável nomeada, como {{codigo}}.');
        } else if (!dynamicVariableIsInPathOrQuery(url)) {
          errors.push('A variável do link deve ficar no caminho ou nos parâmetros, nunca no domínio.');
        }
        const example = button.urlExample.trim();
        if (!example) {
          errors.push('Informe um exemplo para a parte variável do link.');
        } else if (example.length > MAX_URL_EXAMPLE_LENGTH) {
          errors.push('O exemplo do link pode ter no máximo 1.024 caracteres.');
        } else if (/[\u0000-\u001f\u007f]|\{\{|\}\}/.test(example)) {
          errors.push('O exemplo do link não pode conter controles ou variáveis.');
        } else {
          const renderedUrl = url.replace(DYNAMIC_URL_PATTERN, encodeURIComponent(example));
          if (renderedUrl.length > MAX_URL_LENGTH || !validHttpsUrl(renderedUrl)) {
            errors.push('A URL final com o exemplo deve ser HTTPS válida e ter até 2.000 caracteres.');
          }
        }
      }
    }

    if (button.type === 'PHONE_NUMBER') {
      const phoneNumber = button.phoneNumber.trim();
      const phoneDigits = phoneNumber.replace(/\D/g, '');
      if (
        phoneNumber.length > 20
        || !INTERNATIONAL_PHONE_PATTERN.test(phoneNumber)
        || phoneDigits.length < 7
        || phoneDigits.length > 15
        || phoneDigits.startsWith('0')
      ) {
        errors.push('Use um telefone internacional válido, com até 20 caracteres.');
      }
    }

    if (errors.length > 0) rowErrors[button.id] = errors;
  });

  return {
    isValid: generalErrors.length === 0 && Object.keys(rowErrors).length === 0,
    generalErrors,
    rowErrors,
  };
};

export const serializeTemplateButtons = (
  buttons: TemplateButtonDraft[],
): CreateWhatsAppTemplateButton[] => buttons.map((button) => {
  const base = { type: button.type, text: button.text.trim() };
  if (button.type === 'URL') {
    return {
      ...base,
      url: button.url.trim(),
      ...(button.urlMode === 'DYNAMIC'
        ? { example: [button.urlExample.trim()] }
        : {}),
    };
  }
  if (button.type === 'PHONE_NUMBER') {
    return { ...base, phone_number: button.phoneNumber.replace(/\D/g, '') };
  }
  return base;
});

const TemplateButtonsEditor: React.FC<TemplateButtonsEditorProps> = ({
  buttons,
  disabled = false,
  onChange,
  parameterFormat,
  showErrors = false,
}) => {
  const validation = useMemo(
    () => validateTemplateButtons(buttons, parameterFormat),
    [buttons, parameterFormat],
  );
  const counts = useMemo(() => ({
    URL: buttons.filter((button) => button.type === 'URL').length,
    PHONE_NUMBER: buttons.filter((button) => button.type === 'PHONE_NUMBER').length,
  }), [buttons]);
  const isFull = buttons.length >= MAX_BUTTONS;
  const hasQuickReply = buttons.some((button) => button.type === 'QUICK_REPLY');
  const hasCallToAction = buttons.some((button) => button.type !== 'QUICK_REPLY');
  const showDesktopCompatibilityNotice = buttons.length >= 4 || (hasQuickReply && hasCallToAction);

  const addButton = (type: WhatsAppTemplateButtonType) => {
    if (disabled || isFull) return;
    if (type === 'URL' && counts.URL >= MAX_URL_BUTTONS) return;
    if (type === 'PHONE_NUMBER' && counts.PHONE_NUMBER >= MAX_PHONE_BUTTONS) return;
    onChange([...buttons, createTemplateButtonDraft(type)]);
  };

  const updateButton = (id: string, changes: Partial<TemplateButtonDraft>) => {
    onChange(buttons.map((button) => button.id === id ? { ...button, ...changes } : button));
  };

  const removeButton = (id: string) => {
    onChange(buttons.filter((button) => button.id !== id));
  };

  const moveButton = (index: number, offset: -1 | 1) => {
    const destination = index + offset;
    if (destination < 0 || destination >= buttons.length) return;
    const nextButtons = [...buttons];
    [nextButtons[index], nextButtons[destination]] = [nextButtons[destination], nextButtons[index]];
    onChange(nextButtons);
  };

  return (
    <section className={styles.buttonsEditor} aria-labelledby="template-buttons-title">
      <div className={styles.buttonsEditorHeader}>
        <div>
          <h3 id="template-buttons-title">Botões <em>opcional</em></h3>
          <p>Adicione respostas rápidas ou ações que aparecerão abaixo da mensagem.</p>
        </div>
        <span className={styles.buttonsCounter}>{buttons.length}/{MAX_BUTTONS}</span>
      </div>

      <div className={styles.buttonAddActions} aria-label="Adicionar botão ao template">
        <button type="button" onClick={() => addButton('QUICK_REPLY')} disabled={disabled || isFull}>
          <MessageCircleReply aria-hidden="true" /> Resposta rápida
        </button>
        <button
          type="button"
          onClick={() => addButton('URL')}
          disabled={disabled || isFull || counts.URL >= MAX_URL_BUTTONS}
          title={counts.URL >= MAX_URL_BUTTONS ? 'Limite de 2 links atingido' : undefined}
        >
          <ExternalLink aria-hidden="true" /> Site
        </button>
        <button
          type="button"
          onClick={() => addButton('PHONE_NUMBER')}
          disabled={disabled || isFull || counts.PHONE_NUMBER >= MAX_PHONE_BUTTONS}
          title={counts.PHONE_NUMBER >= MAX_PHONE_BUTTONS ? 'Limite de 1 telefone atingido' : undefined}
        >
          <Phone aria-hidden="true" /> Telefone
        </button>
      </div>

      {buttons.length === 0 && (
        <p className={styles.buttonsEmpty}>Sem botões. A mensagem será enviada somente com o conteúdo acima.</p>
      )}

      {buttons.length > 0 && (
        <div className={styles.buttonRows}>
          {buttons.map((button, index) => {
            const rowErrors = showErrors ? validation.rowErrors[button.id] || [] : [];
            const describedBy = rowErrors.length > 0 ? `${button.id}-errors` : undefined;
            return (
              <article key={button.id} className={styles.buttonRow} aria-label={`Botão ${index + 1}`}>
                <div className={styles.buttonRowHeader}>
                  <strong>Botão {index + 1}</strong>
                  <div className={styles.buttonRowControls}>
                    <button
                      type="button"
                      onClick={() => moveButton(index, -1)}
                      disabled={disabled || index === 0}
                      aria-label={`Mover botão ${index + 1} para cima`}
                      title="Mover para cima"
                    >
                      <ArrowUp aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      onClick={() => moveButton(index, 1)}
                      disabled={disabled || index === buttons.length - 1}
                      aria-label={`Mover botão ${index + 1} para baixo`}
                      title="Mover para baixo"
                    >
                      <ArrowDown aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      className={styles.removeButton}
                      onClick={() => removeButton(button.id)}
                      disabled={disabled}
                      aria-label={`Remover botão ${index + 1}`}
                      title="Remover botão"
                    >
                      <Trash2 aria-hidden="true" />
                    </button>
                  </div>
                </div>

                <div className={styles.buttonFields}>
                  <label className={styles.field}>
                    <span>Tipo</span>
                    <select
                      value={button.type}
                      onChange={(event) => updateButton(button.id, {
                        type: event.target.value as WhatsAppTemplateButtonType,
                      })}
                      disabled={disabled}
                    >
                      {(Object.keys(buttonTypeLabel) as WhatsAppTemplateButtonType[]).map((type) => {
                        const typeUnavailable = type === 'URL'
                          ? counts.URL >= MAX_URL_BUTTONS && button.type !== 'URL'
                          : type === 'PHONE_NUMBER'
                            ? counts.PHONE_NUMBER >= MAX_PHONE_BUTTONS && button.type !== 'PHONE_NUMBER'
                            : false;
                        return <option key={type} value={type} disabled={typeUnavailable}>{buttonTypeLabel[type]}</option>;
                      })}
                    </select>
                  </label>

                  <label className={styles.field}>
                    <span>Texto do botão</span>
                    <input
                      value={button.text}
                      onChange={(event) => updateButton(button.id, { text: event.target.value })}
                      maxLength={MAX_BUTTON_TEXT_LENGTH}
                      placeholder={button.type === 'QUICK_REPLY' ? 'Confirmar' : button.type === 'URL' ? 'Ver detalhes' : 'Ligar agora'}
                      disabled={disabled}
                      aria-invalid={rowErrors.length > 0}
                      aria-describedby={describedBy}
                    />
                    <small>{button.text.length}/{MAX_BUTTON_TEXT_LENGTH} caracteres.</small>
                  </label>
                </div>

                {button.type === 'URL' && (
                  <div className={styles.buttonUrlFields}>
                    <label className={styles.field}>
                      <span>Formato do link</span>
                      <select
                        value={button.urlMode}
                        onChange={(event) => updateButton(button.id, {
                          urlMode: event.target.value as TemplateButtonUrlMode,
                        })}
                        disabled={disabled}
                      >
                        <option value="STATIC">Link fixo</option>
                        <option value="DYNAMIC">Link personalizado</option>
                      </select>
                    </label>
                    <label className={styles.field}>
                      <span>URL HTTPS</span>
                      <input
                        value={button.url}
                        onChange={(event) => updateButton(button.id, { url: event.target.value })}
                        maxLength={MAX_URL_LENGTH}
                        placeholder={button.urlMode === 'DYNAMIC'
                          ? parameterFormat === 'POSITIONAL'
                            ? 'https://site.com/pedido/{{1}}'
                            : 'https://site.com/pedido/{{codigo}}'
                          : 'https://site.com/contato'}
                        disabled={disabled}
                        aria-invalid={rowErrors.length > 0}
                        aria-describedby={describedBy}
                      />
                      <small>{button.urlMode === 'DYNAMIC'
                        ? parameterFormat === 'POSITIONAL'
                          ? 'Use uma única {{1}} no fim do caminho ou parâmetro.'
                          : 'Use uma única variável nomeada no fim, como {{codigo}}.'
                        : 'O mesmo endereço será usado em todos os envios.'}</small>
                    </label>
                    {button.urlMode === 'DYNAMIC' && (
                      <label className={styles.field}>
                        <span>Exemplo da parte variável</span>
                        <input
                          value={button.urlExample}
                          onChange={(event) => updateButton(button.id, { urlExample: event.target.value })}
                          maxLength={MAX_URL_EXAMPLE_LENGTH}
                          placeholder="pedido-123"
                          disabled={disabled}
                          aria-invalid={rowErrors.length > 0}
                          aria-describedby={describedBy}
                        />
                        <small>A Meta usa este valor apenas para analisar o template.</small>
                      </label>
                    )}
                  </div>
                )}

                {button.type === 'PHONE_NUMBER' && (
                  <label className={styles.field}>
                    <span>Telefone internacional</span>
                    <input
                      value={button.phoneNumber}
                      onChange={(event) => updateButton(button.id, { phoneNumber: event.target.value })}
                      maxLength={20}
                      inputMode="tel"
                      placeholder="+55 (00) 00000-0000"
                      disabled={disabled}
                      aria-invalid={rowErrors.length > 0}
                      aria-describedby={describedBy}
                    />
                    <small>Inclua código do país; espaços, parênteses, hífen e + são aceitos.</small>
                  </label>
                )}

                {rowErrors.length > 0 && (
                  <ul id={`${button.id}-errors`} className={styles.buttonErrors}>
                    {rowErrors.map((error) => <li key={error}>{error}</li>)}
                  </ul>
                )}
              </article>
            );
          })}
        </div>
      )}

      {showErrors && validation.generalErrors.length > 0 && (
        <ul className={styles.buttonGeneralErrors} role="alert">
          {validation.generalErrors.map((error) => <li key={error}>{error}</li>)}
        </ul>
      )}

      {showDesktopCompatibilityNotice && (
        <div className={styles.desktopButtonNotice} role="status">
          <AlertTriangle aria-hidden="true" />
          <span>
            Esta combinação não é visualizável no WhatsApp Desktop. Oriente o contato a abrir a mensagem no celular; com quatro ou mais botões, dois ficam visíveis e os demais aparecem em “Ver todas as opções”.
          </span>
        </div>
      )}
    </section>
  );
};

export default TemplateButtonsEditor;
