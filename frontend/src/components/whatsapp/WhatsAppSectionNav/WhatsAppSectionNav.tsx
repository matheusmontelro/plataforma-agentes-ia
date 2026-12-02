import React from 'react';
import { Cable, FileText } from 'lucide-react';
import { NavLink } from 'react-router-dom';
import { useTheme } from '../../../contexts/ThemeContext.tsx';
import styles from './WhatsAppSectionNav.module.css';

const NAV_ITEMS = [
  { path: '/whatsapp', label: 'Conexões', icon: Cable, end: true },
  { path: '/whatsapp/templates', label: 'Templates da Meta', icon: FileText, end: false },
];

const WhatsAppSectionNav: React.FC = () => {
  const { isDark } = useTheme();

  return (
    <nav className={styles.root} data-dark={isDark ? 'true' : 'false'} aria-label="Seções do WhatsApp">
      {NAV_ITEMS.map(({ path, label, icon: Icon, end }) => (
        <NavLink
          key={path}
          to={path}
          end={end}
          className={({ isActive }) => `${styles.link} ${isActive ? styles.linkActive : ''}`}
        >
          <Icon aria-hidden="true" />
          <span>{label}</span>
        </NavLink>
      ))}
    </nav>
  );
};

export default WhatsAppSectionNav;
