import React, { useCallback, useContext, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import {
  Button,
  Card,
  CardContent,
  CardHeader,
  Divider,
  Grid,
  Link,
  TextField,
  Typography,
} from '@mui/material';

import { useTheme } from '@mui/material/styles';

import PubSubContext from '../../context/pubsub/context';
import request from '../../utils/request';
import { pluginIsLoaded } from '../../utils/utils';

const PAIR_POLL_MS = 3000;
const DASHBOARD_URL = 'https://developer.spotify.com/dashboard';

// Eigen uitbreiding muziekbox: Spotify-account van de box koppelen
const SettingsSpotify = () => {
  const { t } = useTranslation();
  const theme = useTheme();

  const { state: { 'core.plugins.loaded': plugins } } = useContext(PubSubContext);
  const loaded = pluginIsLoaded(plugins, 'spotify');

  const [status, setStatus] = useState(null);
  const [apiKey, setApiKey] = useState('');
  const [clientId, setClientId] = useState('');
  const [loginUrl, setLoginUrl] = useState(null);
  const [redirected, setRedirected] = useState('');
  const [problem, setProblem] = useState(null);
  const [busy, setBusy] = useState(false);

  const fetchStatus = useCallback(async () => {
    const { result } = await request('spotifySetupStatus');
    if (result) {
      setStatus(result);
      setClientId((current) => current || result.client_id);
    }
  }, []);

  useEffect(() => {
    if (loaded) fetchStatus();
  }, [loaded, fetchStatus]);

  const pairing = !!status?.pairing;

  useEffect(() => {
    if (!pairing) return undefined;
    const timer = setInterval(fetchStatus, PAIR_POLL_MS);
    return () => clearInterval(timer);
  }, [pairing, fetchStatus]);

  // Runs a setup call; returns the result only when it worked
  const run = async (command, kwargs) => {
    setBusy(true);
    setProblem(null);
    const { result, error } = await request(command, kwargs);
    setBusy(false);
    if (error || !result?.ok) {
      setProblem(result?.reason || 'failed');
      return null;
    }
    return result;
  };

  const saveApiKey = async () => {
    if (await run('spotifySetApiKey', { api_key: apiKey })) {
      setApiKey('');
      fetchStatus();
    }
  };

  const startLogin = async () => {
    const result = await run('spotifyStartLogin', { client_id: clientId });
    if (result) {
      setLoginUrl(result.url);
      setRedirected('');
    }
  };

  const finishLogin = async () => {
    if (await run('spotifyFinishLogin', { redirected_url: redirected })) {
      setLoginUrl(null);
      setRedirected('');
      fetchStatus();
    }
  };

  const startPairing = async () => {
    if (await run('spotifyStartPairing')) fetchStatus();
  };

  const cancelPairing = async () => {
    await run('spotifyCancelPairing');
    fetchStatus();
  };

  if (!loaded || !status) return null;

  const { account, account_problem: accountProblem, api_key_set: apiKeySet, authorized,
    device_name: deviceName, pair_result: pairResult, speaker_found: speakerFound,
    speaker_running: speakerRunning } = status;
  // A failed attempt no longer matters once the speaker shows up on the account
  const showPairResult = !pairing && pairResult && (pairResult === 'ok' || !speakerFound);

  const step = { paddingTop: theme.spacing(2), gap: theme.spacing(1) };

  return (
    <Card>
      <CardHeader
        title={t('settings.spotify.title')}
        subheader={t('settings.spotify.description')}
      />
      <Divider />
      <CardContent>
        <Grid container direction="column" sx={{ gap: theme.spacing(0.5) }}>
          <Typography>
            {t('settings.spotify.account')}: {account || t('settings.spotify.not-connected')}
          </Typography>
          <Typography>
            {t('settings.spotify.speaker', { name: deviceName })}: {
              speakerFound ? t('settings.spotify.speaker-ok') : t('settings.spotify.speaker-missing')
            }
          </Typography>
          {authorized && accountProblem &&
            <Typography color="error">{t(`settings.spotify.account-problem.${accountProblem}`)}</Typography>}
          {problem && <Typography color="error">{t(`settings.spotify.problem.${problem}`)}</Typography>}
          {apiKeySet && speakerRunning === false &&
            <Typography color="error">{t('settings.spotify.speaker-not-running')}</Typography>}
          {showPairResult &&
            <Typography color={pairResult === 'ok' ? 'textSecondary' : 'error'}>
              {t(`settings.spotify.pair-result.${pairResult}`)}
            </Typography>}
        </Grid>

        <Grid container direction="column" sx={step}>
          <Typography variant="h6">{t('settings.spotify.step-key.title')}</Typography>
          <Typography variant="body2" color="textSecondary">
            {t('settings.spotify.step-key.help')}{' '}
            <Link href={DASHBOARD_URL} target="_blank" rel="noreferrer">developer.spotify.com</Link>
          </Typography>
          <Typography variant="body2">
            {apiKeySet ? t('settings.spotify.step-key.set') : t('settings.spotify.step-key.not-set')}
          </Typography>
          <TextField
            label={t('settings.spotify.step-key.label')}
            type="password"
            autoComplete="off"
            value={apiKey}
            onChange={(event) => setApiKey(event.target.value)}
          />
          <Button variant="outlined" disabled={busy || !apiKey || pairing} onClick={saveApiKey}>
            {t('settings.spotify.step-key.save')}
          </Button>
        </Grid>

        <Grid container direction="column" sx={step}>
          <Typography variant="h6">{t('settings.spotify.step-login.title')}</Typography>
          <Typography variant="body2" color="textSecondary">
            {t('settings.spotify.step-login.help')}
          </Typography>
          <TextField
            label={t('settings.spotify.step-login.client-id')}
            autoComplete="off"
            value={clientId}
            onChange={(event) => setClientId(event.target.value)}
          />
          <Button variant="outlined" disabled={busy || !clientId} onClick={startLogin}>
            {t('settings.spotify.step-login.start')}
          </Button>
          {loginUrl && (
            <>
              <Link href={loginUrl} target="_blank" rel="noreferrer">
                {t('settings.spotify.step-login.open')}
              </Link>
              <Typography variant="body2" color="textSecondary">
                {t('settings.spotify.step-login.paste-help')}
              </Typography>
              <TextField
                label={t('settings.spotify.step-login.paste')}
                autoComplete="off"
                value={redirected}
                onChange={(event) => setRedirected(event.target.value)}
              />
              <Button variant="contained" disabled={busy || !redirected} onClick={finishLogin}>
                {t('settings.spotify.step-login.finish')}
              </Button>
            </>
          )}
        </Grid>

        <Grid container direction="column" sx={step}>
          <Typography variant="h6">{t('settings.spotify.step-speaker.title')}</Typography>
          <Typography variant="body2" color="textSecondary">
            {t('settings.spotify.step-speaker.help', { name: deviceName })}
          </Typography>
          {pairing ? (
            <>
              <Typography>{t('settings.spotify.step-speaker.waiting', { name: deviceName })}</Typography>
              <Button variant="outlined" onClick={cancelPairing}>
                {t('settings.spotify.step-speaker.cancel')}
              </Button>
            </>
          ) : (
            <Button variant="outlined" disabled={busy || !apiKeySet} onClick={startPairing}>
              {t('settings.spotify.step-speaker.start')}
            </Button>
          )}
        </Grid>
      </CardContent>
    </Card>
  );
};

export default SettingsSpotify;
