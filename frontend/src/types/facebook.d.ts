export {};

declare global {
  interface FacebookAuthResponse {
    code?: string;
  }

  interface FacebookLoginResponse {
    authResponse?: FacebookAuthResponse | null;
    status?: string;
  }

  interface FacebookSdk {
    init(options: {
      appId: string;
      cookie?: boolean;
      version: string;
      xfbml?: boolean;
    }): void;
    login(
      callback: (response: FacebookLoginResponse) => void,
      options: {
        config_id: string;
        extras: {
          featureType?: 'whatsapp_business_app_onboarding';
          sessionInfoVersion: '3';
        };
        override_default_response_type: boolean;
        response_type: 'code';
      },
    ): void;
  }

  interface Window {
    FB?: FacebookSdk;
  }
}
