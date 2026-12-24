<?php
/**
 * Thin client for the Pollen API. The key comes from wp-config (POLLEN_API_KEY)
 * and never leaves the server; nothing here is reachable from a browser.
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

class Pollen_API {

	public static function base_url() {
		return defined( 'POLLEN_API_URL' ) ? rtrim( POLLEN_API_URL, '/' ) : 'https://pollen.organized.info';
	}

	public static function configured() {
		return defined( 'POLLEN_API_KEY' ) && POLLEN_API_KEY !== '';
	}

	/**
	 * One generation. Returns array( 'ok' => bool, 'retryable' => bool,
	 * 'text' => string, 'sources' => array, 'error' => string ).
	 * A generation can take up to ~2.5 min on a degraded swarm (verified on
	 * staging 2026-12-24: 90s timed out a real answer), so 180s: only call this from
	 * cron context, never on a page view.
	 */
	public static function generate( $prompt ) {
		if ( ! self::configured() ) {
			return array( 'ok' => false, 'retryable' => false, 'error' => 'POLLEN_API_KEY is not defined in wp-config.php' );
		}
		$response = wp_remote_post( self::base_url() . '/api/v1/generate', array(
			'timeout' => 180,
			'headers' => array(
				'Content-Type' => 'application/json',
				'X-API-Key'    => POLLEN_API_KEY,
			),
			'body'    => wp_json_encode( array( 'inputs' => $prompt ) ),
		) );
		if ( is_wp_error( $response ) ) {
			return array( 'ok' => false, 'retryable' => true, 'error' => $response->get_error_message() );
		}
		$code = wp_remote_retrieve_response_code( $response );
		$body = json_decode( wp_remote_retrieve_body( $response ), true );
		if ( 429 === $code ) {
			// Over the rate budget: back off, never count as a failed item.
			return array( 'ok' => false, 'retryable' => true, 'rate_limited' => true, 'error' => 'rate limited' );
		}
		if ( 200 !== $code || ! is_array( $body ) ) {
			$msg = is_array( $body ) && isset( $body['error'] ) ? $body['error'] : ( 'HTTP ' . $code );
			// 4xx (bad key, bad input) will not fix itself; 5xx might.
			return array( 'ok' => false, 'retryable' => $code >= 500, 'error' => $msg );
		}
		// The API answers {"ok": true, "outputs": "<text>", "rag_sources":
		// [{title, url, authority}, ...]}; a swarm failure is {"ok": false}.
		if ( empty( $body['ok'] ) ) {
			$msg = isset( $body['code'] ) ? $body['code'] : 'generation failed';
			return array( 'ok' => false, 'retryable' => true, 'error' => $msg );
		}
		$text    = isset( $body['outputs'] ) && is_string( $body['outputs'] ) ? trim( $body['outputs'] ) : '';
		$sources = isset( $body['rag_sources'] ) && is_array( $body['rag_sources'] ) ? $body['rag_sources'] : array();
		if ( '' === $text ) {
			return array( 'ok' => false, 'retryable' => true, 'error' => 'empty answer' );
		}
		return array( 'ok' => true, 'retryable' => false, 'text' => $text, 'sources' => $sources, 'error' => '' );
	}
}
