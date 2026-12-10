"! The model of ZAGENT_DATA_SRV, built at runtime from the allow-list: one
"! entity type and set per enabled TABL/VIEW/DDLS object, one function import
"! per enabled FUNC object. An object that cannot be mapped is left out and
"! logged. The service's model provider class delegates DEFINE and
"! GET_LAST_MODIFIED here and holds no logic of its own.
CLASS zcl_agent_data_model DEFINITION
  PUBLIC
  FINAL
  CREATE PUBLIC.

  PUBLIC SECTION.
    "! Raise it when this class changes, so that a cached model is rebuilt.
    CONSTANTS c_model_stamp TYPE timestamp VALUE '20261103170000'.

    "! @parameter io_model | The model to fill: MODEL of the model provider class
    METHODS constructor
      IMPORTING io_model TYPE REF TO /iwbep/if_mgw_odata_model.

    "! Defines the entity types, sets and function imports of the allow-list.
    METHODS define
      RAISING /iwbep/cx_mgw_med_exception.

    "! The latest of iv_base, c_model_stamp and the allow-list's last change.
    "! @parameter iv_base | What the framework's GET_LAST_MODIFIED answers
    CLASS-METHODS last_modified
      IMPORTING iv_base                 TYPE timestamp
      RETURNING VALUE(rv_last_modified) TYPE timestamp.

  PRIVATE SECTION.
    DATA mo_model   TYPE REF TO /iwbep/if_mgw_odata_model.
    DATA mo_catalog TYPE REF TO zcl_agent_data_catalog.
    DATA mo_fields  TYPE REF TO zcl_agent_data_fields.

    METHODS define_entity
      IMPORTING is_object TYPE zcl_agent_data_catalog=>ty_object
      RAISING   zcx_agent_data
                /iwbep/cx_mgw_med_exception.

    METHODS define_function
      IMPORTING is_object TYPE zcl_agent_data_catalog=>ty_object
      RAISING   zcx_agent_data
                /iwbep/cx_mgw_med_exception.

    METHODS define_table_result
      IMPORTING is_signature TYPE zcl_agent_data_function=>ty_signature
                iv_type_name TYPE /iwbep/if_mgw_med_odata_types=>ty_e_med_entity_name
      RAISING   zcx_agent_data
                /iwbep/cx_mgw_med_exception.

    METHODS define_flat_result
      IMPORTING is_signature TYPE zcl_agent_data_function=>ty_signature
                iv_type_name TYPE /iwbep/if_mgw_med_odata_types=>ty_e_med_entity_name
      RAISING   /iwbep/cx_mgw_med_exception.

    METHODS apply_field
      IMPORTING io_property TYPE REF TO /iwbep/if_mgw_odata_property
                is_field    TYPE zcl_agent_data_fields=>ty_field
      RAISING   /iwbep/cx_mgw_med_exception.

ENDCLASS.


CLASS zcl_agent_data_model IMPLEMENTATION.

  METHOD constructor.
    mo_model   = io_model.
    mo_catalog = NEW #( ).
    mo_fields  = NEW #( ).
  ENDMETHOD.

  METHOD define.
    DATA(lo_log) = NEW zcl_agent_data_log( ).

    mo_model->set_schema_namespace( 'ZAGENT_DATA_SRV' ).

    LOOP AT mo_catalog->enabled_objects( ) INTO DATA(ls_object).
      TRY.
          IF ls_object-object_type = 'FUNC'.
            define_function( ls_object ).
          ELSE.
            define_entity( ls_object ).
          ENDIF.
        CATCH zcx_agent_data INTO DATA(lx_skip).
          lo_log->write( iv_object_name = ls_object-object_name
                         iv_operation   = zcl_agent_data_log=>c_operation-skip
                         iv_filter_text = lx_skip->get_text( ) ).
      ENDTRY.
    ENDLOOP.
  ENDMETHOD.

  METHOD last_modified.
    rv_last_modified = iv_base.
    IF rv_last_modified < c_model_stamp.
      rv_last_modified = c_model_stamp.
    ENDIF.
    DATA(lv_change) = NEW zcl_agent_data_catalog( )->last_change( ).
    " an empty allow-list, or rows without CHANGED_AT, give 0: nothing to add,
    " and the conversion refuses a zero timestamp
    IF lv_change IS INITIAL.
      RETURN.
    ENDIF.
    DATA lv_short TYPE timestamp.
    lv_short = cl_abap_tstmp=>move_to_short( lv_change ).
    IF rv_last_modified < lv_short.
      rv_last_modified = lv_short.
    ENDIF.
  ENDMETHOD.

  METHOD define_entity.
    " Described first: a refused object leaves nothing behind in the model.
    DATA(lt_fields) = mo_fields->describe(
      iv_structure = is_object-object_name
      it_rules     = mo_catalog->field_rules( is_object-object_name ) ).

    DATA(lo_entity) = mo_model->create_entity_type(
      iv_entity_type_name = CONV #( zcl_agent_data_catalog=>odata_name( is_object-object_name ) )
      iv_def_entity_set   = abap_false ).

    LOOP AT lt_fields INTO DATA(ls_field).
      DATA(lo_property) = lo_entity->create_property(
        iv_property_name  = CONV #( zcl_agent_data_catalog=>odata_name( ls_field-fieldname ) )
        iv_abap_fieldname = ls_field-fieldname ).
      IF ls_field-is_key = abap_true.
        lo_property->set_is_key( ).
      ENDIF.
      apply_field( io_property = lo_property is_field = ls_field ).
      lo_property->set_nullable( xsdbool( ls_field-is_key = abap_false ) ).
      lo_property->set_creatable( abap_false ).
      lo_property->set_updatable( abap_false ).
      lo_property->set_sortable( abap_true ).
      lo_property->set_filterable( xsdbool( ls_field-is_client = abap_false ) ).
    ENDLOOP.

    lo_entity->bind_structure( iv_structure_name   = CONV #( is_object-object_name )
                               iv_bind_conversions = abap_true ).

    DATA(lo_set) = lo_entity->create_entity_set(
      CONV #( zcl_agent_data_catalog=>entity_set_name( is_object-object_name ) ) ).
    " the allow-list's PURPOSE is the set's sap:label; an empty one adds none
    IF is_object-purpose IS NOT INITIAL.
      lo_set->create_annotation( 'sap' )->add(
        iv_key = 'label' iv_value = CONV string( is_object-purpose ) ).
    ENDIF.
    lo_set->set_creatable( abap_false ).
    lo_set->set_updatable( abap_false ).
    lo_set->set_deletable( abap_false ).
    lo_set->set_pageable( abap_true ).
    lo_set->set_addressable( abap_true ).
  ENDMETHOD.

  METHOD define_function.
    DATA(ls_signature) = NEW zcl_agent_data_function( )->signature( is_object-object_name ).
    IF ls_signature-mappable = abap_false.
      RAISE EXCEPTION TYPE zcx_agent_data
        EXPORTING textid = zcx_agent_data=>not_mappable
                  iv_v1  = is_object-object_name
                  iv_v2  = ls_signature-reason.
    ENDIF.

    DATA(lv_name) = zcl_agent_data_catalog=>odata_name( is_object-object_name ).
    DATA lv_type_name TYPE /iwbep/if_mgw_med_odata_types=>ty_e_med_entity_name.
    lv_type_name = |{ lv_name }_Result|.

    IF ls_signature-table_param IS NOT INITIAL.
      define_table_result( is_signature = ls_signature iv_type_name = lv_type_name ).
    ELSE.
      define_flat_result( is_signature = ls_signature iv_type_name = lv_type_name ).
    ENDIF.

    DATA(lo_action) = mo_model->create_action( CONV #( lv_name ) ).
    lo_action->set_http_method( 'GET' ).
    lo_action->set_return_complex_type( lv_type_name ).
    lo_action->set_return_multiplicity(
      COND #( WHEN ls_signature-table_param IS NOT INITIAL
              THEN /iwbep/if_mgw_med_odata_types=>gcs_cardinality-cardinality_0_n
              ELSE /iwbep/if_mgw_med_odata_types=>gcs_cardinality-cardinality_1_1 ) ).
    " the allow-list's PURPOSE is the function import's sap:label; an empty one adds none
    IF is_object-purpose IS NOT INITIAL.
      lo_action->/iwbep/if_mgw_odata_annotatabl~create_annotation( 'sap' )->add(
        iv_key = 'label' iv_value = CONV string( is_object-purpose ) ).
    ENDIF.

    LOOP AT ls_signature-inputs INTO DATA(ls_input).
      DATA(lo_parameter) = lo_action->create_input_parameter(
        iv_parameter_name = CONV #( zcl_agent_data_catalog=>odata_name( ls_input-name ) )
        iv_abap_fieldname = ls_input-field-fieldname ).
      DATA(lo_input_property) = CAST /iwbep/if_mgw_odata_property( lo_parameter ).
      apply_field( io_property = lo_input_property is_field = ls_input-field ).
      lo_input_property->set_nullable( ls_input-optional ).
      lo_input_property->bind_data_element( CONV #( ls_input-field-rollname ) ).
    ENDLOOP.
  ENDMETHOD.

  METHOD define_table_result.
    DATA(lt_fields) = mo_fields->describe( iv_structure   = is_signature-line_structure
                                           iv_require_key = abap_false ).
    DATA(lo_type) = mo_model->create_complex_type( iv_type_name ).
    LOOP AT lt_fields INTO DATA(ls_field).
      DATA(lo_property) = lo_type->create_property(
        iv_property_name  = CONV #( zcl_agent_data_catalog=>odata_name( ls_field-fieldname ) )
        iv_abap_fieldname = ls_field-fieldname ).
      apply_field( io_property = lo_property is_field = ls_field ).
    ENDLOOP.
    lo_type->bind_structure( iv_structure_name = is_signature-line_structure ).
  ENDMETHOD.

  METHOD define_flat_result.
    DATA(lo_type) = mo_model->create_complex_type( iv_type_name ).
    LOOP AT is_signature-outputs INTO DATA(ls_output).
      DATA(lo_property) = lo_type->create_property(
        iv_property_name  = CONV #( zcl_agent_data_catalog=>odata_name( ls_output-name ) )
        iv_abap_fieldname = ls_output-field-fieldname ).
      apply_field( io_property = lo_property is_field = ls_output-field ).
      lo_property->bind_data_element( CONV #( ls_output-field-rollname ) ).
    ENDLOOP.
  ENDMETHOD.

  METHOD apply_field.
    CASE is_field-edm_type.
      WHEN zcl_agent_data_fields=>c_edm-string.
        io_property->set_type_edm_string( ).
        IF is_field-max_length > 0.
          io_property->set_maxlength( is_field-max_length ).
        ENDIF.
      WHEN zcl_agent_data_fields=>c_edm-datetime.
        io_property->set_type_edm_datetime( ).
        io_property->set_precison( 7 ).
      WHEN zcl_agent_data_fields=>c_edm-time.
        io_property->set_type_edm_time( ).
      WHEN zcl_agent_data_fields=>c_edm-byte.
        io_property->set_type_edm_byte( ).
      WHEN zcl_agent_data_fields=>c_edm-int16.
        io_property->set_type_edm_int16( ).
      WHEN zcl_agent_data_fields=>c_edm-int32.
        io_property->set_type_edm_int32( ).
      WHEN zcl_agent_data_fields=>c_edm-int64.
        io_property->set_type_edm_int64( ).
      WHEN zcl_agent_data_fields=>c_edm-decimal.
        io_property->set_type_edm_decimal( ).
        io_property->set_precison( is_field-scale ).
        io_property->set_maxlength( is_field-precision ).
      WHEN zcl_agent_data_fields=>c_edm-double.
        io_property->set_type_edm_double( ).
      WHEN zcl_agent_data_fields=>c_edm-binary.
        io_property->set_type_edm_binary( ).
        IF is_field-max_length > 0.
          io_property->set_maxlength( is_field-max_length ).
        ENDIF.
    ENDCASE.
    io_property->/iwbep/if_mgw_odata_annotatabl~create_annotation( 'sap' )->add(
      iv_key   = 'label'
      iv_value = is_field-label ).
  ENDMETHOD.

ENDCLASS.
