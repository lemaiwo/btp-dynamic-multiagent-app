"! One request of the agent data service: allow-list, authority check, read or
"! call, and exactly one log row, whatever the outcome.
CLASS zcl_agent_data_service DEFINITION
  PUBLIC
  FINAL
  CREATE PUBLIC.

  PUBLIC SECTION.
    TYPES:
      BEGIN OF ty_options,
        select     TYPE string_table,
        where      TYPE string,
        orderby    TYPE zcl_agent_data_query=>tt_order,
        top        TYPE i,
        skip       TYPE i,
        with_count TYPE abap_bool,
      END OF ty_options.

    "! @parameter io_auth | authority checker; default ZCL_AGENT_DATA_AUTH
    METHODS constructor
      IMPORTING io_auth TYPE REF TO zif_agent_data_auth OPTIONAL.

    METHODS read_set
      IMPORTING iv_entity_set    TYPE csequence
                is_options       TYPE ty_options OPTIONAL
      RETURNING VALUE(rs_result) TYPE zcl_agent_data_query=>ty_result
      RAISING   zcx_agent_data.

    METHODS read_entity
      IMPORTING iv_entity_set    TYPE csequence
                it_keys          TYPE zcl_agent_data_query=>tt_key_values
      RETURNING VALUE(rs_result) TYPE zcl_agent_data_query=>ty_result
      RAISING   zcx_agent_data.

    METHODS call_function
      IMPORTING iv_function_import TYPE csequence
                it_parameters      TYPE zcl_agent_data_function=>tt_name_values OPTIONAL
      RETURNING VALUE(rr_data)     TYPE REF TO data
      RAISING   zcx_agent_data.

  PRIVATE SECTION.
    DATA mo_auth    TYPE REF TO zif_agent_data_auth.
    DATA mo_catalog TYPE REF TO zcl_agent_data_catalog.
    DATA mo_query   TYPE REF TO zcl_agent_data_query.
    DATA mo_log     TYPE REF TO zcl_agent_data_log.

    "! The request of one allow-listed object, after its authority check.
    METHODS prepared_request
      IMPORTING iv_entity_set     TYPE csequence
                is_options        TYPE ty_options OPTIONAL
      EXPORTING ev_object_name    TYPE zagent_data_log-object_name
                ev_operation      TYPE zagent_data_log-operation
      RETURNING VALUE(rs_request) TYPE zcl_agent_data_query=>ty_request
      RAISING   zcx_agent_data.

    METHODS elapsed_ms
      IMPORTING iv_start     TYPE i
      RETURNING VALUE(rv_ms) TYPE i.

ENDCLASS.


CLASS zcl_agent_data_service IMPLEMENTATION.

  METHOD constructor.
    mo_auth    = COND #( WHEN io_auth IS BOUND THEN io_auth ELSE NEW zcl_agent_data_auth( ) ).
    mo_catalog = NEW #( ).
    mo_query   = NEW #( ).
    mo_log     = NEW #( ).
  ENDMETHOD.

  METHOD read_set.
    DATA lv_start TYPE i.
    DATA lv_object TYPE zagent_data_log-object_name.
    DATA lv_operation TYPE zagent_data_log-operation VALUE zcl_agent_data_log=>c_operation-error.
    GET RUN TIME FIELD lv_start.
    lv_object = iv_entity_set.
    TRY.
        DATA(ls_request) = prepared_request(
          EXPORTING iv_entity_set  = iv_entity_set
                    is_options     = is_options
          IMPORTING ev_object_name = lv_object
                    ev_operation   = lv_operation ).
        rs_result = mo_query->select( ls_request ).
        mo_log->write( iv_object_name = lv_object
                       iv_operation   = zcl_agent_data_log=>c_operation-query
                       iv_filter_text = is_options-where
                       iv_row_count   = rs_result-row_count
                       iv_duration_ms = elapsed_ms( lv_start ) ).
      CATCH zcx_agent_data INTO DATA(lx_failed).
        mo_log->write( iv_object_name = lv_object
                       iv_operation   = lv_operation
                       iv_filter_text = lx_failed->get_text( )
                       iv_duration_ms = elapsed_ms( lv_start ) ).
        RAISE EXCEPTION lx_failed.
    ENDTRY.
  ENDMETHOD.

  METHOD read_entity.
    DATA lv_start TYPE i.
    DATA lv_object TYPE zagent_data_log-object_name.
    DATA lv_operation TYPE zagent_data_log-operation VALUE zcl_agent_data_log=>c_operation-error.
    GET RUN TIME FIELD lv_start.
    lv_object = iv_entity_set.
    TRY.
        DATA(ls_request) = prepared_request(
          EXPORTING iv_entity_set  = iv_entity_set
          IMPORTING ev_object_name = lv_object
                    ev_operation   = lv_operation ).
        rs_result = mo_query->select_by_key( is_request = ls_request it_keys = it_keys ).
        mo_log->write( iv_object_name = lv_object
                       iv_operation   = zcl_agent_data_log=>c_operation-get
                       iv_row_count   = rs_result-row_count
                       iv_duration_ms = elapsed_ms( lv_start ) ).
      CATCH zcx_agent_data INTO DATA(lx_failed).
        mo_log->write( iv_object_name = lv_object
                       iv_operation   = lv_operation
                       iv_filter_text = lx_failed->get_text( )
                       iv_duration_ms = elapsed_ms( lv_start ) ).
        RAISE EXCEPTION lx_failed.
    ENDTRY.
  ENDMETHOD.

  METHOD call_function.
    DATA lv_start TYPE i.
    DATA lv_object TYPE zagent_data_log-object_name.
    DATA lv_operation TYPE zagent_data_log-operation VALUE zcl_agent_data_log=>c_operation-error.
    DATA(lo_function) = NEW zcl_agent_data_function( ).
    GET RUN TIME FIELD lv_start.
    lv_object = iv_function_import.
    TRY.
        DATA(ls_object) = mo_catalog->object_by_function_import( iv_function_import ).
        lv_object = ls_object-object_name.
        IF mo_auth->may_call( ls_object-object_name ) = abap_false.
          lv_operation = zcl_agent_data_log=>c_operation-denied.
          RAISE EXCEPTION TYPE zcx_agent_data
            EXPORTING textid = zcx_agent_data=>no_call_authority
                      iv_v1  = ls_object-object_name.
        ENDIF.
        DATA(ls_signature) = lo_function->signature( ls_object-object_name ).
        IF ls_signature-mappable = abap_false.
          RAISE EXCEPTION TYPE zcx_agent_data
            EXPORTING textid = zcx_agent_data=>not_mappable
                      iv_v1  = ls_object-object_name
                      iv_v2  = ls_signature-reason.
        ENDIF.
        rr_data = lo_function->call( is_signature = ls_signature it_parameters = it_parameters ).
        mo_log->write( iv_object_name = lv_object
                       iv_operation   = zcl_agent_data_log=>c_operation-call
                       iv_duration_ms = elapsed_ms( lv_start ) ).
      CATCH zcx_agent_data INTO DATA(lx_failed).
        mo_log->write( iv_object_name = lv_object
                       iv_operation   = lv_operation
                       iv_filter_text = lx_failed->get_text( )
                       iv_duration_ms = elapsed_ms( lv_start ) ).
        RAISE EXCEPTION lx_failed.
    ENDTRY.
  ENDMETHOD.

  METHOD prepared_request.
    ev_operation = zcl_agent_data_log=>c_operation-error.
    DATA(ls_object) = mo_catalog->object_by_entity_set( iv_entity_set ).
    ev_object_name = ls_object-object_name.
    IF mo_auth->may_read( iv_object_name = ls_object-object_name
                          iv_object_type = ls_object-object_type ) = abap_false.
      ev_operation = zcl_agent_data_log=>c_operation-denied.
      RAISE EXCEPTION TYPE zcx_agent_data
        EXPORTING textid = zcx_agent_data=>no_read_authority
                  iv_v1  = ls_object-object_name.
    ENDIF.
    rs_request = VALUE #(
      object_name = ls_object-object_name
      object_type = ls_object-object_type
      max_rows    = zcl_agent_data_catalog=>max_rows( ls_object )
      fields      = NEW zcl_agent_data_fields( )->describe(
                      iv_structure = ls_object-object_name
                      it_rules     = mo_catalog->field_rules( ls_object-object_name ) )
      select      = is_options-select
      where       = is_options-where
      orderby     = is_options-orderby
      top         = is_options-top
      skip        = is_options-skip
      with_count  = is_options-with_count ).
  ENDMETHOD.

  METHOD elapsed_ms.
    DATA lv_now TYPE i.
    GET RUN TIME FIELD lv_now.
    rv_ms = ( lv_now - iv_start ) / 1000.
  ENDMETHOD.

ENDCLASS.
