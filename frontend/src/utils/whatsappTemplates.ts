import type {
  WhatsAppTemplate,
  WhatsAppTemplateButton,
  WhatsAppTemplateHeaderMediaType,
} from '../services/api.ts';

const VARIABLE_PATTERN = /\{\{\s*([^{}]+?)\s*\}\}/g;
const DYNAMIC_URL_VARIABLE_PATTERN = /\{\{\s*([^{}]+?)\s*\}\}\s*$/;
const TEMPLATE_BUTTON_FALLBACK_LABELS: Record<string, string> = {
  COPY_CODE: 'Copiar código',
  FLOW: 'Abrir fluxo',
  OTP: 'Código de autenticação',
  CATALOG: 'Abrir catálogo',
  MPM: 'Ver produtos',
};

const isRecord = (value: unknown): value is Record<string, unknown> => (
  Boolean(value && typeof value === 'object' && !Array.isArray(value))
);

export const normalizeTemplateButtons = (value: unknown): WhatsAppTemplateButton[] => {
  if (!Array.isArray(value)) return [];

  return value.flatMap((rawButton) => {
    if (!isRecord(rawButton)) return [];
    const type = String(rawButton.type || '').trim().toUpperCase();
    if (!type) return [];
    const text = String(rawButton.text || '').trim()
      || TEMPLATE_BUTTON_FALLBACK_LABELS[type]
      || type.toLowerCase().replaceAll('_', ' ');

    const example = Array.isArray(rawButton.example)
      ? rawButton.example
        .filter((item): item is string => typeof item === 'string')
        .map((item) => item.trim())
        .filter(Boolean)
      : undefined;

    return [{
      type,
      text,
      ...(type === 'URL' ? { url: String(rawButton.url || '').trim() } : {}),
      ...(type === 'PHONE_NUMBER'
        ? { phone_number: String(rawButton.phone_number || '').trim() }
        : {}),
      ...(example && example.length > 0 ? { example } : {}),
    }];
  });
};

export const getTemplateButtons = (template: WhatsAppTemplate): WhatsAppTemplateButton[] => {
  const component = template.components.find((item) => item.type.toUpperCase() === 'BUTTONS');
  return normalizeTemplateButtons(component?.buttons);
};

export const getDynamicTemplateButtonVariable = (
  button: WhatsAppTemplateButton,
): string | null => {
  if (button.type !== 'URL' || !button.url) return null;
  const match = button.url.match(DYNAMIC_URL_VARIABLE_PATTERN);
  return match?.[1]?.trim() || null;
};

export const encodeTemplateButtonUrlValue = (value: string): string | null => {
  try {
    return encodeURIComponent(value).replace(
      /[!'()*]/g,
      (character) => `%${character.charCodeAt(0).toString(16).toUpperCase()}`,
    );
  } catch {
    return null;
  }
};

export const renderTemplateButtonUrl = (
  button: WhatsAppTemplateButton,
  value?: string,
): string => {
  if (button.type !== 'URL') return '';
  const rawUrl = String(button.url || '').trim();
  const variable = getDynamicTemplateButtonVariable(button);
  if (!variable) return rawUrl;
  const replacement = value !== undefined
    ? String(value).trim()
    : String(button.example?.[0] || '').trim();
  if (!replacement.trim()) return rawUrl;
  const encodedValue = encodeTemplateButtonUrlValue(replacement);
  return encodedValue === null
    ? rawUrl
    : rawUrl.replace(DYNAMIC_URL_VARIABLE_PATTERN, encodedValue);
};

export const getTemplateBody = (template: WhatsAppTemplate): string => {
  const body = template.components.find((component) => component.type.toUpperCase() === 'BODY');
  return typeof body?.text === 'string' ? body.text : '';
};

export const getTemplateHeader = (template: WhatsAppTemplate): string => {
  const header = template.components.find((component) => component.type.toUpperCase() === 'HEADER');
  return typeof header?.text === 'string' ? header.text : '';
};

export const getTemplateHeaderFormat = (template: WhatsAppTemplate): string | null => {
  const header = template.components.find((component) => component.type.toUpperCase() === 'HEADER');
  const format = typeof header?.format === 'string' ? header.format.trim().toUpperCase() : '';
  return format || null;
};

export const getTemplateHeaderMediaType = (
  template: WhatsAppTemplate,
): WhatsAppTemplateHeaderMediaType | null => {
  const format = getTemplateHeaderFormat(template);
  if (format === 'IMAGE') return 'image';
  if (format === 'VIDEO') return 'video';
  if (format === 'DOCUMENT') return 'document';
  return null;
};

export const getTemplateFooter = (template: WhatsAppTemplate): string => {
  const footer = template.components.find((component) => component.type.toUpperCase() === 'FOOTER');
  return typeof footer?.text === 'string' ? footer.text : '';
};

export const getTemplateVariables = (template: WhatsAppTemplate): string[] => {
  if (Array.isArray(template.variables) && template.variables.length > 0) {
    return template.variables.map(String);
  }

  const variables: string[] = [];
  template.components.forEach((component) => {
    const text = typeof component.text === 'string' ? component.text : '';
    for (const match of text.matchAll(VARIABLE_PATTERN)) {
      const variable = match[1]?.trim();
      if (variable && !variables.includes(variable)) variables.push(variable);
    }
  });

  if ((template.parameter_format || 'POSITIONAL').toUpperCase() === 'POSITIONAL') {
    return variables.sort((left, right) => Number(left) - Number(right));
  }
  return variables;
};

export const renderTemplateText = (
  template: WhatsAppTemplate,
  values: Record<string, string>,
): string => {
  const body = getTemplateBody(template);
  return body.replace(VARIABLE_PATTERN, (original, rawVariable: string) => {
    const variable = String(rawVariable).trim();
    return values[variable]?.trim() || original;
  });
};

export const templateCategoryLabel = (category: string): string => {
  const normalized = category.toUpperCase();
  if (normalized === 'MARKETING') return 'Marketing';
  if (normalized === 'AUTHENTICATION') return 'Autenticação';
  if (normalized === 'UTILITY') return 'Utilidade';
  return category || 'Template';
};
